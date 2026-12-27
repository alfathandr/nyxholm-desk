"""Typed, schema-validated configuration for the three Python bots.

Every number in the strategy spec is a field here (never hardcoded in a strategy). A config is
stored as JSON per bot; the effective config for one evaluation is

    base  <-  accountProfileOverrides[profile]  <-  instrumentOverrides[instrument]

where override objects are *flat* (``{"minTpToSpreadMultiplier": 4.0}``): each key is routed to
the section (risk / filters / strategy) that declares it.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from annotated_types import Ge, Gt, Le, Lt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.instruments import SUPPORTED_INSTRUMENTS, normalize_instrument
from app.risk.limits_version import limit_off

BUILT_IN_BOTS: tuple[str, ...] = ("mm_hunter", "trend_runner")
# Every bot of this engine: the built-in ones, then the bots its user imported (app.pybots.custom).
# An engine process serves one user, so these registries are the whole of what that user can run.
# They are changed in place; import the object, never a copy of it.
BOT_IDS: list[str] = list(BUILT_IN_BOTS)
BOT_NAMES: dict[str, str] = {
    "ai_autopilot": "AI Autopilot",
    "mm_hunter": "MM Hunter",
    "trend_runner": "Trend Runner",
    # A position opened by one of the bots whose ledger row is not written yet.
    "python_bot": "Bot Python",
    "manual": "Manual",
}
BOT_SHORT: dict[str, str] = {
    "ai_autopilot": "AI",
    "mm_hunter": "MM",
    "trend_runner": "Runner",
    "manual": "Manual",
}
STRATEGY_VERSION = "1.0.0"
# Bump when config fields are added or change meaning; schemaHash in /health covers the rest.
CONFIG_SCHEMA_VERSION = 4
ACCOUNT_PROFILES: tuple[str, ...] = ("standard_cent", "standard", "pro", "raw_spread", "zero")
EXECUTION_MODES: tuple[str, ...] = ("off", "live")
ExecutionMode = Literal["off", "live"]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


def is_custom(bot_id: str) -> bool:
    return bot_id.startswith("custom_")


class RiskConfig(_Section):
    capitalUsd: float | None = Field(
        None,
        gt=0,
        le=1_000_000,
        description="Modal yang dipilih pengguna untuk bot ini (USD). Hanya catatan preset.",
    )
    enableRiskCap: bool = Field(
        True,
        description=(
            "Saklar batas riskPerTradeUsd. False: fixedLot, atau lot minimum broker, tetap dipakai "
            "walau risikonya di atas riskPerTradeUsd. Tanpa fixedLot, riskPerTradeUsd tetap "
            "menentukan ukuran lot."
        ),
    )
    enableLossStreakCooldown: bool = Field(
        True, description="Saklar jeda setelah maxConsecutiveLosses rugi beruntun."
    )
    enableTradesPerHour: bool = Field(True, description="Saklar batas maxTradesPerHour.")
    enablePositionLimit: bool = Field(
        True, description="Saklar batas maxOpenPositions dan maxPositionsPerInstrument."
    )
    maxOpenPositions: int = Field(2, ge=1, le=5, description="Posisi terbuka maksimum bot ini.")
    maxPositionsPerInstrument: int = Field(
        1, ge=1, le=3, description="Posisi maksimum bot ini per instrumen (inventory cap)."
    )
    riskPerTradeUsd: float = Field(
        0.5, gt=0, le=100, description="Risiko USD per trade (jarak SL x volume x kontrak)."
    )
    maxDailyLossUsd: float = Field(
        1.5, gt=0, le=1000, description="Batas rugi harian bot (WIB); tercapai = DAY_HALTED."
    )
    maxConsecutiveLosses: int = Field(3, ge=1, le=20, description="Rugi beruntun sebelum COOLDOWN.")
    cooldownSecondsAfterStreak: int = Field(
        900, ge=60, le=86400, description="Lama COOLDOWN setelah streak rugi (detik)."
    )
    maxTradesPerHour: int = Field(
        6, ge=1, le=120, description="Batas entry per jam (anti overtrading / spam bug)."
    )
    requireSL: bool = Field(True, description="SL wajib di setiap entry (tidak bisa dimatikan).")
    maxLot: float | None = Field(
        None, gt=0, le=100, description="Plafon lot bot (tetap dibatasi maxLot global)."
    )
    fixedLot: float | None = Field(
        None,
        gt=0,
        le=100,
        description=(
            "Lot tetap per entry (null = hitung dari riskPerTradeUsd). Tetap dibatasi maxLot, "
            "maxLot global, dan tidak boleh berisiko > riskPerTradeUsd. Dipakai juga sebagai "
            "dasar konversi slFixedUsd/tpFixedUsd."
        ),
    )
    adaptiveLot: bool = Field(
        False,
        description=(
            "Lot adaptif dari jarak SL (default mati). Aktif: fixedLot tidak dipakai sebagai lot; "
            "lot = riskPerTradeUsd / risiko per lot, dibulatkan ke bawah, dibatasi maxLot dan "
            "maxLot global. Di bawah lot minimum berarti sinyal dilewati. Mengaktifkannya pada "
            "bot live yang lotnya bisa naik memerlukan confirmLive=true."
        ),
    )
    enableDailyLossHalt: bool = Field(
        True,
        description=(
            "Saklar utama halt rugi harian (DAY_HALTED). Default true. Halt hanya berlaku bila "
            "mode eksekusi bot ada di dailyHaltAppliesToExecutionModes. Mematikannya pada bot "
            "live memerlukan confirmLive=true."
        ),
    )
    dailyHaltAppliesToExecutionModes: list[Literal["live"]] = Field(
        default_factory=lambda: ["live"],
        description=(
            "Mode eksekusi yang terkena halt rugi harian. Default [live]. "
            "Mengeluarkan live dari daftar memerlukan "
            "confirmLive=true; start ke live mengaktifkan kembali otomatis."
        ),
    )
    positionLimitScope: Literal["per_instrument", "all_instruments"] = Field(
        "per_instrument",
        description=(
            "Cakupan maxOpenPositions. per_instrument (default): maxOpenPositions dan "
            "maxPositionsPerInstrument (posisi/layer, termasuk pyramid) dihitung hanya dari "
            "posisi bot di instrumen itu, jadi posisi di instrumen lain tidak mengurangi jatah; "
            "nilai bisa beda per instrumen lewat instrumentOverrides. all_instruments: perilaku "
            "lama, maxOpenPositions menghitung posisi bot di semua instrumen. Batas global akun "
            "(Hard Risk Guard) dan koordinasi maxTotalOpenPositionsAllBots tetap berlaku."
        ),
    )

    maxRiskPctOfEquity: float | None = Field(
        None,
        gt=0,
        le=100,
        description=(
            "Plafon risiko per trade dalam persen equity (null = mati). Anggaran efektif = "
            "min(riskPerTradeUsd, persen x equity). Equity atau margin bebas 0/tidak terbaca = "
            "sinyal dilewati; lot minimum tidak dipaksakan. Tidak berlaku di backtest. "
            "Mengosongkan atau menaikkannya pada bot live memerlukan confirmLive=true."
        ),
    )
    countExternalPositions: bool = Field(
        True,
        description=(
            "true (default): posisi manual/tak dikenal di broker memakan jatah posisi bot, jadi "
            "posisi manual bisa memblokir entry. false: posisi manual diabaikan untuk jatah bot "
            "(posisi bot yang hilang dari ledger tetap dihitung; Hard Risk Guard global tetap "
            "menghitung semuanya). Mematikannya pada bot live memerlukan confirmLive=true."
        ),
    )

    @field_validator("requireSL")
    @classmethod
    def _sl_required(cls, v: bool) -> bool:
        if not v:
            raise ValueError("requireSL tidak boleh false")
        return v


class FiltersConfig(_Section):
    maxQuoteAgeMs: int = Field(3000, ge=200, le=60000, description="Umur quote maksimum (ms).")
    minTpToSpreadMultiplier: float = Field(
        4.0, ge=1.0, le=50, description="Jarak TP minimal = kelipatan spread."
    )
    maxSpreadSpikeMultiplier: float = Field(
        1.8, ge=1.0, le=10, description="Spread saat ini / median spread 60 menit maksimum."
    )
    maxSpreadPrice: float | None = Field(
        None, gt=0, description="Spread maksimum dalam satuan harga (kosong = pakai guard global)."
    )
    maxSpreadCostUsd: float | None = Field(
        None, gt=0, description="Biaya spread maksimum per lot terpakai (USD)."
    )
    allowPendingOrders: bool = Field(
        False, description="Bot selalu market order; XAUUSD tidak pernah pending."
    )
    blackoutWindowsWib: list[str] = Field(
        default_factory=list,
        description=(
            "Jendela jam WIB berulang tempat bot TIDAK boleh entry (rollover/news rutin), "
            'mis. ["04:55-05:10", "Mon-Fri 19:25-19:40"]. Default kosong (tidak aktif).'
        ),
    )
    pauseOnNews: bool = Field(
        True,
        description=(
            "true (default): bot tidak membuka posisi di sekitar rilis data besar AS (CPI, PPI, "
            "NFP, JOLTS, GDP, PCE, FOMC). Posisi yang terbuka tetap dikelola."
        ),
    )
    newsMinutesBefore: int = Field(
        15, ge=0, le=240, description="Jeda mulai sekian menit sebelum rilis."
    )
    newsMinutesAfter: int = Field(
        10, ge=0, le=240, description="Jeda berakhir sekian menit setelah rilis."
    )
    activeHoursWib: list[str] = Field(
        default_factory=list,
        max_length=10,
        description=(
            "Jadwal bot: jam WIB saat bot boleh entry di semua instrumen, mis. "
            '["Mon-Fri 14:00-23:00"]. Bila diisi, menggantikan allowedSessionsWib. Kosong = '
            "tanpa jadwal. Posisi yang terbuka tetap dikelola di luar jadwal."
        ),
    )
    allowedSessionsWib: dict[str, list[str]] = Field(
        default_factory=dict,
        description='Jendela jam WIB per instrumen, mis. {"XAUUSD": ["13:00-23:30"]}.',
    )

    @field_validator("allowedSessionsWib")
    @classmethod
    def _sessions(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for inst, wins in v.items():
            canon = normalize_instrument(inst)
            for w in wins:
                parse_window_days(w)
            out[canon] = list(wins)
        return out

    @field_validator("blackoutWindowsWib", "activeHoursWib")
    @classmethod
    def _blackouts(cls, v: list[str]) -> list[str]:
        for w in v:
            parse_window_days(w)
        return list(v)

    @field_validator("allowPendingOrders")
    @classmethod
    def _market_only(cls, v: bool) -> bool:
        if v:
            raise ValueError("bot Python hanya mengirim market order (allowPendingOrders=false)")
        return v


class DirectionCooldown(_Section):
    """Jeda SEMENTARA satu arah setelah SL beruntun. Tidak pernah permanen."""

    enabled: bool = Field(False, description="Aktifkan jeda arah (default mati).")
    afterLosses: int = Field(2, ge=1, le=10, description="SL searah beruntun sebelum jeda.")
    blockBars: int = Field(12, ge=1, le=288, description="Lama jeda dalam candle M5.")
    releaseOnStructureChange: bool = Field(
        True,
        description=(
            "Jeda dilepas lebih awal bila M5 close menembus struktur ke arah yang dijeda "
            "(sell: di bawah low terendah lookbackBars sebelum SL terakhir; buy: sebaliknya)."
        ),
    )


class HtfNonOpposing(_Section):
    """Entry counter-trend hanya bila HTF tidak kuat melawan."""

    enabled: bool = Field(False, description="Aktifkan filter HTF (default mati).")
    timeframe: Literal["M15", "H1"] = Field("M15", description="Timeframe HTF.")
    emaPeriod: int = Field(20, ge=5, le=100, description="EMA untuk posisi harga dan slope.")
    minAdx: float = Field(
        20.0, ge=0, le=100, description="ADX HTF minimal agar tren dianggap kuat melawan."
    )


class ConfirmationCandle(_Section):
    """Tunggu candle berikutnya menutup melewati candle rejeksi."""

    enabled: bool = Field(False, description="Aktifkan konfirmasi candle (default mati).")
    level: Literal["body", "extreme"] = Field(
        "body",
        description=(
            "body: close melewati body candle sweep; extreme: melewati ujung seberangnya "
            "(sell: low, buy: high)."
        ),
    )


class MmHunterStrategy(_Section):
    reverseSignal: bool = Field(
        False,
        description="Balik arah sinyal entry (buy jadi sell); jarak SL/TP tetap sama.",
    )
    maxAdx: float = Field(26.0, ge=5, le=60, description="ADX M15 maksimum (rezim ranging).")
    maxVarianceRatio: float = Field(1.05, ge=0.3, le=2.0, description="VR(4) M5 maksimum.")
    lookbackBars: int = Field(24, ge=8, le=200, description="Bar M5 untuk swing high/low.")
    minSweepAtr: float = Field(0.15, ge=0, le=3, description="Tembus minimal swing (x ATR M5).")
    maxSweepAtr: float = Field(1.2, gt=0, le=5, description="Tembus maksimal swing (x ATR M5).")
    minWickRatio: float = Field(0.40, ge=0, le=1, description="Rasio wick rejeksi minimal.")
    minVwapZScore: float = Field(
        1.8, ge=0.5, le=5, description="|VWAP z-score| alternatif rejeksi."
    )
    minRr: float = Field(1.1, ge=0.5, le=10, description="R:R minimal.")
    slBufferAtr: float = Field(
        0.35, ge=0, le=3, description="Buffer SL di luar ekor sweep (x ATR M5)."
    )
    minSlSpreadMultiplier: float = Field(
        3.0, ge=1, le=20, description="Jarak SL minimal (x spread)."
    )
    targetMode: Literal["vwap", "mid_range", "atr_multiple"] = Field(
        "vwap", description="Target TP: VWAP intraday, 50% mid-range, atau kelipatan ATR."
    )
    tpAtrMultiple: float = Field(1.5, gt=0, le=10, description="TP untuk targetMode=atr_multiple.")
    maxHoldBarsM5: int = Field(12, ge=1, le=288, description="Time-decay exit (bar M5).")
    stagnantBandR: float = Field(
        0.25, ge=0, le=2, description="Profit |R| di bawah ini dianggap stagnan di sekitar BE."
    )
    abortAdxThreshold: float = Field(32.0, ge=10, le=80, description="ADX M15 informed-flow abort.")
    trailingEnabled: bool = Field(
        True,
        description=(
            "SL+ trailing bawaan: setelah trailingArmTpRatio jarak TP tercapai, SL mengunci "
            "sebagian profit puncak. Tidak berjalan bila management.trailEnabled aktif "
            "(setelan itu yang dipakai)."
        ),
    )
    trailingArmTpRatio: float = Field(
        0.65, gt=0, le=1, description="Trailing aktif saat profit mencapai rasio jarak TP ini."
    )
    trailingLockRatio: float = Field(
        0.55, gt=0, lt=1, description="Rasio profit puncak yang dikunci SL setelah aktif."
    )
    trailingMinStepSpreadMultiplier: float = Field(
        0.5, ge=0, le=10, description="Langkah minimal geser SL trailing (x spread)."
    )
    directionCooldown: DirectionCooldown = Field(
        default_factory=DirectionCooldown, description="Jeda arah setelah SL beruntun."
    )
    requireHtfNonOpposing: HtfNonOpposing = Field(
        default_factory=HtfNonOpposing, description="Tolak entry melawan tren HTF yang kuat."
    )
    confirmationCandle: ConfirmationCandle = Field(
        default_factory=ConfirmationCandle, description="Konfirmasi candle setelah sweep."
    )


class TrendRunnerStrategy(_Section):
    reverseSignal: bool = Field(
        False,
        description="Balik arah sinyal entry (buy jadi sell); jarak SL/TP tetap sama.",
    )
    squeezeLookbackBars: int = Field(10, ge=3, le=100, description="Bar M15 untuk cek squeeze.")
    squeezeAtrRatioMax: float = Field(0.85, gt=0, le=2, description="ATR ratio maks saat kompresi.")
    breakoutAtrRatioMin: float = Field(1.15, gt=0, le=5, description="ATR ratio min saat breakout.")
    minVarianceRatio: float = Field(1.05, ge=0.3, le=3, description="VR(4) M15 minimal.")
    donchianPeriod: int = Field(20, ge=5, le=200, description="Periode Donchian M15.")
    minClv: float = Field(0.65, ge=0, le=1, description="|CLV| candle breakout minimal.")
    maxBreakoutExtensionAtr: float = Field(1.0, gt=0, le=5, description="Anti-chase (x ATR M15).")
    minRoomAtr: float = Field(2.0, ge=0, le=20, description="Ruang ke struktur H1 (x ATR M15).")
    h1EmaPeriod: int = Field(50, ge=5, le=400, description="EMA H1 penentu arah.")
    slAtrMultiplier: float = Field(2.0, gt=0, le=10, description="SL awal (x ATR M15).")
    tpAtrMultiplier: float = Field(6.0, gt=0, le=50, description="TP awal (x ATR M15).")
    partialTpR: float = Field(1.2, gt=0, le=10, description="Partial TP pada R ini.")
    partialClosePct: float = Field(40.0, gt=0, lt=100, description="Persen volume partial close.")
    beBufferSpreadMultiplier: float = Field(1.0, ge=0, le=10, description="Buffer BE+ (x spread).")
    trailingMode: Literal["chandelier_atr", "donchian_midpoint", "vwap_band"] = Field(
        "chandelier_atr",
        description=(
            "Mode trailing SL+ bawaan trend_runner (aktif setelah partial/BE+). Berbeda dari "
            "management.trailMode: bawaan jalan lebih dulu; management.* hanya bila bot tidak "
            "menghasilkan aksi, atau semua bawaan dimatikan lewat "
            "management.useBuiltInManagement=false."
        ),
    )
    trailingAtrMultiplier: float = Field(2.2, gt=0, le=10, description="Chandelier (x ATR M15).")
    trailingLookbackBars: int = Field(22, ge=3, le=200, description="Lookback chandelier.")
    vwapBandAtr: float = Field(0.5, ge=0, le=5, description="Buffer VWAP band (x ATR M15).")
    pyramidBelowMinLot: Literal["skip", "round_up_if_risk_ok"] = Field(
        "skip",
        description=(
            "Bila ukuran layer-2 di bawah lot minimum: skip (default) atau dibulatkan ke lot "
            "minimum hanya bila risikonya masih di dalam anggaran dan plafon lot."
        ),
    )
    enablePyramiding: bool = Field(True, description="Izinkan layer-2 pyramiding.")
    pyramidMinProfitR: float = Field(1.5, gt=0, le=20, description="Profit layer-1 minimal (R).")
    pyramidSizeRatio: float = Field(0.5, gt=0, le=1, description="Ukuran layer-2 / layer-1.")
    pyramidPullbackAtr: float = Field(
        0.5, ge=0, le=5, description="Pullback minimal dari puncak sebelum continuation (x ATR M5)."
    )


class RuleStrategy(_Section):
    """Tunable part of an imported bot. Its rules are the definition itself (app.pybots.rules)."""

    reverseSignal: bool = Field(
        False,
        description="Balik arah sinyal entry (buy jadi sell); jarak SL/TP tetap sama.",
    )
    minSlSpreadMultiplier: float = Field(
        1.5, ge=1, le=20, description="Jarak SL minimal (x spread). SL lebih dekat dilebarkan."
    )
    maxHoldBars: int | None = Field(
        None, ge=1, le=2000, description="Posisi ditutup setelah sekian candle (null = mati)."
    )


class ManagementConfig(_Section):
    """Pengelolaan posisi terbuka yang seragam untuk semua bot (BE, SL+/trailing, partial TP).

    Semua saklar default OFF supaya perilaku lama bot tidak berubah. Aturan ini berjalan hanya
    bila logika bawaan strategi bot tidak menghasilkan aksi pada siklus itu. Karena ini bagian
    dari config, agen AI dapat mengubahnya lewat jalur config biasa (divalidasi, diaudit, ada
    rollback) tanpa perubahan kode.

    Satuan pemicu: ``r`` = kelipatan jarak SL awal, ``tp_ratio`` = rasio jarak entry ke TP,
    ``atr`` = kelipatan ATR M15.
    """

    beEnabled: bool = Field(False, description="Geser SL ke Break-Even+ saat pemicu tercapai.")
    beTriggerUnit: Literal["r", "tp_ratio", "atr", "usd", "price"] = Field(
        "r",
        description=(
            "Satuan pemicu BE: r, tp_ratio, atr (ATR M15), usd (floating profit USD posisi), "
            "price (jarak harga dari entry; XAUUSD 1 pip = 0.10)."
        ),
    )
    beTriggerValue: float = Field(
        1.0, gt=0, le=100000, description="Nilai pemicu BE (sesuai satuan)."
    )
    beBufferSpread: float = Field(
        0.5, ge=0, le=10, description="Buffer BE+ di atas entry+spread (x spread)."
    )
    trailEnabled: bool = Field(False, description="Aktifkan SL+ / trailing stop.")
    trailMode: Literal["peak_lock", "atr_chandelier", "fixed_distance_r"] = Field(
        "peak_lock",
        description=(
            "peak_lock: kunci sebagian profit puncak. atr_chandelier: SL = puncak - k x ATR M15. "
            "fixed_distance_r: SL = harga - jarak tetap (kelipatan R)."
        ),
    )
    trailArmUnit: Literal["r", "tp_ratio", "atr", "usd", "price"] = Field(
        "r", description="Satuan pemicu aktif trailing (sama seperti beTriggerUnit)."
    )
    trailArmValue: float = Field(1.0, gt=0, le=100000, description="Nilai pemicu aktif trailing.")
    trailLockRatio: float = Field(
        0.5, gt=0, lt=1, description="peak_lock: rasio profit puncak yang dikunci."
    )
    trailAtrMultiplier: float = Field(
        2.0, gt=0, le=10, description="atr_chandelier: jarak SL dari puncak (x ATR M15)."
    )
    trailDistanceR: float = Field(
        0.8, gt=0, le=10, description="fixed_distance_r: jarak SL dari harga (kelipatan R)."
    )
    trailMinStepSpread: float = Field(
        0.5, ge=0, le=10, description="Langkah minimal geser SL trailing (x spread)."
    )
    partialEnabled: bool = Field(False, description="Tutup sebagian posisi saat pemicu tercapai.")
    partialAtR: float = Field(1.0, gt=0, le=20, description="Partial TP pada profit R ini.")
    partialPct: float = Field(50.0, gt=0, lt=100, description="Persen volume yang ditutup.")
    partialMoveToBe: bool = Field(True, description="Geser SL ke BE+ setelah partial.")
    slMode: Literal["atr", "fixed_price", "fixed_usd"] = Field(
        "atr",
        description=(
            "Sumber jarak SL awal. atr: hitungan bawaan strategi. fixed_price: slFixedPrice "
            "(satuan harga; XAUUSD 1 pip = 0.10). fixed_usd: slFixedUsd pada lot tetap "
            "(risk.fixedLot, atau lot minimum bila kosong). Floor minSlSpreadMultiplier "
            "tetap berlaku."
        ),
    )
    slFixedPrice: float | None = Field(None, gt=0, le=100000, description="Jarak SL tetap (harga).")
    slFixedUsd: float | None = Field(None, gt=0, le=100000, description="Rugi SL tetap (USD).")
    tpMode: Literal["atr", "fixed_price", "fixed_usd"] = Field(
        "atr", description="Sumber jarak TP awal (arti sama seperti slMode)."
    )
    tpFixedPrice: float | None = Field(None, gt=0, le=100000, description="Jarak TP tetap (harga).")
    tpFixedUsd: float | None = Field(None, gt=0, le=100000, description="Untung TP tetap (USD).")
    noTpRunner: bool = Field(
        False,
        description=(
            "Mode runner tanpa TP tetap: posisi dibuka tanpa TP dan hanya ditutup SL/trailing "
            "(SL tetap wajib). Butuh trailEnabled=true; partialEnabled boleh dipakai sebelum "
            "runner."
        ),
    )
    beWhenPartialSkipped: bool = Field(
        False,
        description=(
            "Bila partial generik dilewati karena volume terlalu kecil (mis. 0.01), langsung "
            "pindahkan SL ke BE+ seperti partialMoveToBe. Default mati."
        ),
    )
    useBuiltInManagement: bool = Field(
        True,
        description=(
            "true: aturan BE/trailing/partial bawaan strategi bot (strategy.*) berjalan dulu dan "
            "aturan management.* hanya bila bot tidak menghasilkan aksi. false: aksi SL/partial "
            "bawaan strategi diabaikan sehingga management.* jadi satu-satunya sumber (exit "
            "paksa seperti time-stop tetap berjalan)."
        ),
    )

    @model_validator(mode="after")
    def _consistent(self) -> ManagementConfig:
        for side in ("sl", "tp"):
            mode = getattr(self, f"{side}Mode")
            if mode == "fixed_price" and getattr(self, f"{side}FixedPrice") is None:
                raise ValueError(f"{side}Mode=fixed_price butuh {side}FixedPrice")
            if mode == "fixed_usd" and getattr(self, f"{side}FixedUsd") is None:
                raise ValueError(f"{side}Mode=fixed_usd butuh {side}FixedUsd")
        if self.noTpRunner and not self.trailEnabled:
            raise ValueError("noTpRunner butuh trailEnabled=true (SL harus tetap bergerak)")
        return self


STRATEGY_MODELS: dict[str, type[_Section]] = {
    "mm_hunter": MmHunterStrategy,
    "trend_runner": TrendRunnerStrategy,
}

_ALL_WEEK = ["00:00-23:59"]
_FX_GOLD = ["13:00-23:30"]

DEFAULTS: dict[str, dict[str, Any]] = {
    "mm_hunter": {
        "instruments": ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"],
        "risk": {
            "maxOpenPositions": 2,
            "maxPositionsPerInstrument": 1,
            "riskPerTradeUsd": 0.5,
            "maxDailyLossUsd": 1.5,
            "maxConsecutiveLosses": 3,
            "cooldownSecondsAfterStreak": 1800,
            "maxTradesPerHour": 4,
        },
        "filters": {
            "maxQuoteAgeMs": 3000,
            "minTpToSpreadMultiplier": 4.0,
            "maxSpreadSpikeMultiplier": 1.8,
            "allowedSessionsWib": {
                "XAUUSD": ["07:00-23:30"],
                "EURUSD": ["07:00-23:30"],
                "XAGUSD": ["07:00-23:30"],
                "GBPUSD": ["07:00-23:30"],
                "USDJPY": ["07:00-23:30"],
                "BTCUSD": _ALL_WEEK,
                "ETHUSD": _ALL_WEEK,
            },
        },
        "strategy": MmHunterStrategy().model_dump(),
        "instrumentOverrides": {"XAUUSD": {"minTpToSpreadMultiplier": 4.5}},
        "accountProfileOverrides": {"standard_cent": {"minTpToSpreadMultiplier": 5.0}},
    },
    "trend_runner": {
        "instruments": ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"],
        "risk": {
            "maxOpenPositions": 2,
            "maxPositionsPerInstrument": 2,
            "riskPerTradeUsd": 1.0,
            "maxDailyLossUsd": 2.0,
            "maxConsecutiveLosses": 3,
            "cooldownSecondsAfterStreak": 3600,
            "maxTradesPerHour": 3,
        },
        "filters": {
            "maxQuoteAgeMs": 5000,
            "minTpToSpreadMultiplier": 6.0,
            "maxSpreadSpikeMultiplier": 2.0,
            "allowedSessionsWib": {},
        },
        "strategy": TrendRunnerStrategy().model_dump(),
        "instrumentOverrides": {},
        "accountProfileOverrides": {},
    },
}


class BotConfig(BaseModel):
    """Stored config of one bot (lifecycle flags live in runtime state, mirrored here)."""

    model_config = ConfigDict(extra="forbid")

    botId: str
    enabled: bool = False
    executionMode: ExecutionMode = "off"
    instruments: list[str]
    accountKey: str | None = Field(
        None,
        max_length=80,
        description=(
            "Ikat bot ke satu akun (kunci akun aktif, lihat /capabilities.account.key). Bila "
            "diisi dan akun aktif berbeda, entry ditolak BLOCKED_ACCOUNT_MISMATCH. Null = "
            "akun aktif mana pun."
        ),
    )
    risk: RiskConfig
    filters: FiltersConfig
    strategy: dict[str, Any]
    management: ManagementConfig = Field(default_factory=ManagementConfig)
    instrumentOverrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    accountProfileOverrides: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("instruments")
    @classmethod
    def _instruments(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for inst in v:
            canon = normalize_instrument(inst)
            if canon not in SUPPORTED_INSTRUMENTS:
                raise ValueError(f"instrumen tidak didukung: {inst}")
            if canon not in out:
                out.append(canon)
        # An empty list is allowed: every instrument toggled off = the bot scans nothing (open
        # positions are still managed until they close).
        return out


_DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _parse_days(spec: str) -> set[int]:
    """``Mon-Fri``, ``Sat``, ``Mon,Wed,Fri`` -> weekday numbers (Mon = 0)."""
    days: set[int] = set()
    for part in spec.split(","):
        part = part.strip().lower()
        if "-" in part:
            a, b = (x.strip()[:3] for x in part.split("-"))
            if a not in _DAYS or b not in _DAYS:
                raise ValueError(f"hari tidak valid: {spec!r}")
            i, j = _DAYS[a], _DAYS[b]
            days |= set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))
        else:
            if part[:3] not in _DAYS:
                raise ValueError(f"hari tidak valid: {spec!r}")
            days.add(_DAYS[part[:3]])
    return days


def parse_window_days(window: str) -> tuple[set[int] | None, int, int]:
    """``"Mon-Fri 13:00-23:30"`` -> ({0..4}, 780, 1410); no day prefix -> days None (every day)."""
    txt = window.strip()
    days: set[int] | None = None
    if " " in txt:
        prefix, txt = txt.rsplit(" ", 1)
        try:
            days = _parse_days(prefix)
        except ValueError as exc:
            raise ValueError(f"jendela sesi tidak valid: {window!r}") from exc
    a, b = parse_window(txt)
    return days, a, b


def parse_window(window: str) -> tuple[int, int]:
    """``"13:00-23:30"`` -> (780, 1410) minutes of the WIB day. A leading day spec
    (``Mon-Fri 13:00-23:30``) is accepted and ignored here; see ``parse_window_days``."""
    window = window.strip().rsplit(" ", 1)[-1]
    try:
        a, b = window.split("-")
        ha, ma = (int(x) for x in a.strip().split(":"))
        hb, mb = (int(x) for x in b.strip().split(":"))
    except Exception as exc:
        raise ValueError(f"jendela sesi tidak valid: {window!r}") from exc
    if not (0 <= ha < 24 and 0 <= hb < 24 and 0 <= ma < 60 and 0 <= mb < 60):
        raise ValueError(f"jendela sesi tidak valid: {window!r}")
    return ha * 60 + ma, hb * 60 + mb


def in_windows(minute_of_day: int, windows: list[str], weekday: int | None = None) -> bool:
    """True when the WIB minute (and, if given, WIB weekday 0=Mon) lies in any window.

    A window that crosses midnight belongs to the day it STARTS on: its after-midnight part
    matches the following weekday.
    """
    for w in windows:
        days, a, b = parse_window_days(w)
        crosses = a > b
        if crosses:
            first = minute_of_day >= a
            second = minute_of_day <= b
            if not (first or second):
                continue
            if days is None or weekday is None:
                return True
            day = weekday if first else (weekday - 1) % 7
            if day in days:
                return True
            continue
        if a <= minute_of_day <= b and (days is None or weekday is None or weekday in days):
            return True
    return False


def default_config(bot_id: str) -> dict[str, Any]:
    if bot_id not in DEFAULTS:
        raise KeyError(bot_id)
    cfg = copy.deepcopy(DEFAULTS[bot_id])
    cfg["botId"] = bot_id
    cfg["enabled"] = False
    cfg["executionMode"] = "off"
    return validate_config(bot_id, cfg).model_dump()


def deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(dict(base))
    for k, v in patch.items():
        if (
            isinstance(v, Mapping)
            and isinstance(out.get(k), Mapping)
            and k not in ("allowedSessionsWib",)
        ):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


# Keys that older versions stored in bot configs. Dropped silently on every load.
RETIRED_KEYS = ("aiGuardian",)


def drop_retired_keys(raw: Mapping[str, Any]) -> dict[str, Any]:
    """``raw`` without retired keys, also inside instrument/account overrides, so a config saved
    by an older version keeps all its other values instead of failing validation."""

    def clean(block: Any) -> Any:
        if not isinstance(block, Mapping):
            return block
        return {k: v for k, v in block.items() if k.partition(".")[0] not in RETIRED_KEYS}

    out = clean(raw)
    for scope in ("instrumentOverrides", "accountProfileOverrides"):
        if isinstance(out.get(scope), Mapping):
            out[scope] = {name: clean(block) for name, block in out[scope].items()}
    return out


def _section_keys(bot_id: str) -> dict[str, set[str]]:
    return {
        "risk": set(RiskConfig.model_fields),
        "filters": set(FiltersConfig.model_fields),
        "strategy": set(STRATEGY_MODELS[bot_id].model_fields),
        "management": set(ManagementConfig.model_fields),
    }


def _route_flat(bot_id: str, flat: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    sections = _section_keys(bot_id)
    routed: dict[str, dict[str, Any]] = {
        "risk": {},
        "filters": {},
        "strategy": {},
        "management": {},
    }
    for key, val in flat.items():
        if "." in key:
            sec, _, name = key.partition(".")
            if sec in routed and name in sections[sec]:
                routed[sec][name] = val
                continue
        for sec, names in sections.items():
            if key in names:
                routed[sec][key] = val
                break
        else:
            raise ValueError(f"kunci override tidak dikenal: {key}")
    return routed


# Keys that an instrument/account override may never carry: lifecycle and identity belong to the
# bot, and the hard rules (SL wajib, market order saja) are not tunable per instrument.
FORBIDDEN_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "enabled",
        "executionMode",
        "botId",
        "instruments",
        "accountKey",
        "instrumentOverrides",
        "accountProfileOverrides",
        "requireSL",
        "risk.requireSL",
        "allowPendingOrders",
        "filters.allowPendingOrders",
    }
)


def override_key_target(bot_id: str, key: str) -> tuple[str, str]:
    """Flat override key -> (section, field), using the same routing as ``_route_flat``.
    Raises ValueError for an unknown or forbidden key."""
    if key in FORBIDDEN_OVERRIDE_KEYS:
        raise ValueError(f"kunci tidak boleh di-override per instrumen: {key}")
    sections = _section_keys(bot_id)
    if "." in key:
        sec, _, name = key.partition(".")
        if sec in sections and name in sections[sec]:
            return sec, name
    for sec, names in sections.items():
        if key in names:
            return sec, key
    raise ValueError(f"kunci override tidak dikenal: {key}")


def canonical_override_key(bot_id: str, key: str) -> str:
    """``risk.riskPerTradeUsd`` and ``riskPerTradeUsd`` name the same field: store the bare name
    when it routes to the same section, otherwise keep the dotted form."""
    sec, name = override_key_target(bot_id, key)
    try:
        bare = override_key_target(bot_id, name)
    except ValueError:
        return f"{sec}.{name}"
    return name if bare == (sec, name) else f"{sec}.{name}"


def section_model(bot_id: str, section: str) -> type[BaseModel]:
    return {
        "risk": RiskConfig,
        "filters": FiltersConfig,
        "strategy": STRATEGY_MODELS[bot_id],
        "management": ManagementConfig,
    }[section]


class ConfigError(ValueError):
    """Config rejected. ``errors`` = readable strings, ``items`` = structured (path, message,
    received, allowed, min, max) so an API client can correct the value without guessing."""

    def __init__(self, errors: list[str], items: list[dict[str, Any]] | None = None) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors
        if items is None:
            items = []
            for e in errors:
                path, sep, msg = e.partition(": ")
                items.append({"path": path, "message": msg} if sep else {"path": "", "message": e})
        self.items = items


_QUOTED = re.compile(r"'([^']+)'")


def structured_errors(exc: ValidationError, prefix: str = "") -> list[dict[str, Any]]:
    """Pydantic errors -> [{path, message, received?, allowed?, min?, max?}]."""
    out: list[dict[str, Any]] = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", ()))
        path = f"{prefix}{loc}" if prefix else loc
        item: dict[str, Any] = {"path": path, "message": str(e.get("msg"))}
        inp = e.get("input")
        if isinstance(inp, str | int | float | bool) or inp is None:
            item["received"] = inp
        ctx = e.get("ctx") or {}
        if e.get("type") == "literal_error" and isinstance(ctx.get("expected"), str):
            item["allowed"] = _QUOTED.findall(ctx["expected"])
        for key, name in (("ge", "min"), ("gt", "min"), ("le", "max"), ("lt", "max")):
            if key in ctx:
                item[name] = ctx[key]
        out.append(item)
    return out


def validate_config(bot_id: str, raw: Mapping[str, Any]) -> BotConfig:
    """Validate a full config dict. Raises ConfigError with readable messages."""
    if bot_id not in BOT_IDS:
        raise ConfigError([f"botId tidak dikenal: {bot_id}"])
    raw = drop_retired_keys(raw)
    errors: list[str] = []
    try:
        cfg = BotConfig.model_validate({**raw, "botId": bot_id})
    except ValidationError as exc:
        raise ConfigError(_fmt_errors(exc), structured_errors(exc)) from exc
    items: list[dict[str, Any]] = []
    strat_strs: list[str] = []
    try:
        STRATEGY_MODELS[bot_id].model_validate(cfg.strategy)
    except ValidationError as exc:
        strat_strs = [f"strategy.{e}" for e in _fmt_errors(exc)]
        errors.extend(strat_strs)
        items.extend(structured_errors(exc, "strategy."))
    for scope, overrides, allowed in (
        ("instrumentOverrides", cfg.instrumentOverrides, None),
        ("accountProfileOverrides", cfg.accountProfileOverrides, ACCOUNT_PROFILES),
    ):
        for key, flat in overrides.items():
            if allowed is not None and key not in allowed:
                errors.append(f"{scope}.{key}: profil akun tidak dikenal")
                continue
            if allowed is None and normalize_instrument(key) not in SUPPORTED_INSTRUMENTS:
                errors.append(f"{scope}.{key}: instrumen tidak didukung")
                continue
            try:
                eff = _build_effective(bot_id, cfg, [flat])
            except (ValueError, ValidationError) as exc:
                msgs = _fmt_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]
                errors.extend(f"{scope}.{key}: {m}" for m in msgs)
                continue
            if (
                eff.risk.enablePositionLimit
                and eff.risk.maxPositionsPerInstrument > eff.risk.maxOpenPositions
            ):
                errors.append(
                    f"{scope}.{key}: maxPositionsPerInstrument "
                    f"{eff.risk.maxPositionsPerInstrument} tidak boleh > maxOpenPositions "
                    f"{eff.risk.maxOpenPositions}"
                )
    if (
        cfg.risk.enablePositionLimit
        and cfg.risk.maxPositionsPerInstrument > cfg.risk.maxOpenPositions
    ):
        errors.append("risk.maxPositionsPerInstrument tidak boleh > risk.maxOpenPositions")
    strat = cfg.strategy
    if bot_id == "mm_hunter" and strat.get("minSweepAtr", 0) >= strat.get("maxSweepAtr", 1):
        errors.append("strategy.minSweepAtr harus < strategy.maxSweepAtr")
    if bot_id == "trend_runner" and strat.get("squeezeAtrRatioMax", 0) >= strat.get(
        "breakoutAtrRatioMin", 1
    ):
        errors.append("strategy.squeezeAtrRatioMax harus < strategy.breakoutAtrRatioMin")
    if errors:
        plain = [e for e in errors if e not in strat_strs]
        raise ConfigError(errors, items + ConfigError(plain).items)
    return cfg


def _fmt_errors(exc: ValidationError) -> list[str]:
    out = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", ()))
        out.append(f"{loc}: {e.get('msg')}" if loc else str(e.get("msg")))
    return out


class EffectiveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    botId: str
    instrument: str
    risk: RiskConfig
    filters: FiltersConfig
    strategy: Any  # one of STRATEGY_MODELS
    management: ManagementConfig = Field(default_factory=ManagementConfig)

    def sessions(self) -> list[str] | None:
        """WIB windows in which entries are allowed: the user's schedule, else the bot's own."""
        return self.filters.activeHoursWib or self.filters.allowedSessionsWib.get(self.instrument)


def _build_effective(
    bot_id: str, cfg: BotConfig, layers: list[Mapping[str, Any]], instrument: str = "XAUUSD"
) -> EffectiveConfig:
    risk = cfg.risk.model_dump()
    filters = cfg.filters.model_dump()
    strat = dict(cfg.strategy)
    mgmt = cfg.management.model_dump()
    for flat in layers:
        routed = _route_flat(bot_id, flat)
        risk.update(routed["risk"])
        filters.update(routed["filters"])
        strat.update(routed["strategy"])
        mgmt.update(routed["management"])
    return EffectiveConfig(
        botId=bot_id,
        instrument=instrument,
        risk=RiskConfig.model_validate(risk),
        filters=FiltersConfig.model_validate(filters),
        strategy=STRATEGY_MODELS[bot_id].model_validate(strat),
        management=ManagementConfig.model_validate(mgmt),
    )


def effective_config(
    cfg: BotConfig, instrument: str, account_profile: str | None
) -> EffectiveConfig:
    canon = normalize_instrument(instrument)
    layers: list[Mapping[str, Any]] = []
    if account_profile and account_profile in cfg.accountProfileOverrides:
        layers.append(cfg.accountProfileOverrides[account_profile])
    for key, flat in cfg.instrumentOverrides.items():
        if normalize_instrument(key) == canon:
            layers.append(flat)
    return _build_effective(cfg.botId, cfg, layers, canon)


def check_against_global(cfg: BotConfig, limits: Any) -> list[str]:
    """Bot sub-limits may never exceed the global Hard Risk Guard."""
    errors: list[str] = []

    def dec(v: Any) -> float | None:
        try:
            return float(str(v)) if v is not None and str(v).strip() else None
        except ValueError:
            return None

    g_daily = dec(getattr(limits, "max_daily_loss_usd", None))
    if (
        g_daily
        and g_daily > 0
        and cfg.risk.enableDailyLossHalt
        and cfg.risk.maxDailyLossUsd > g_daily
    ):
        errors.append(
            f"risk.maxDailyLossUsd {cfg.risk.maxDailyLossUsd} melebihi global maxDailyLossUsd "
            f"{g_daily}"
        )
    g_trade = dec(getattr(limits, "max_risk_per_trade_usd", None))
    if g_trade and g_trade > 0 and cfg.risk.riskPerTradeUsd > g_trade:
        errors.append(
            f"risk.riskPerTradeUsd {cfg.risk.riskPerTradeUsd} melebihi global "
            f"maxRiskPerTradeUsd {g_trade}"
        )
    g_lot = dec(getattr(limits, "max_lot_per_trade", None))
    if (
        g_lot
        and not limit_off(limits, "lotPerTrade")
        and cfg.risk.maxLot is not None
        and cfg.risk.maxLot > g_lot
    ):
        errors.append(f"risk.maxLot {cfg.risk.maxLot} melebihi global maxLotPerTrade {g_lot}")
    g_pos = getattr(limits, "max_open_positions", None)
    if (
        isinstance(g_pos, int)
        and cfg.risk.enablePositionLimit
        and not limit_off(limits, "openPositions")
        and cfg.risk.maxOpenPositions > g_pos
    ):
        errors.append(
            f"risk.maxOpenPositions {cfg.risk.maxOpenPositions} melebihi global "
            f"maxOpenPositions {g_pos}"
        )
    return errors


def config_diff(old: Any, new: Any, prefix: str = "") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(old, Mapping) and isinstance(new, Mapping):
        for k in sorted(set(old) | set(new)):
            p = f"{prefix}.{k}" if prefix else str(k)
            if k not in old:
                out.append({"path": p, "from": None, "to": new[k]})
            elif k not in new:
                out.append({"path": p, "from": old[k], "to": None})
            else:
                out.extend(config_diff(old[k], new[k], p))
    elif old != new:
        out.append({"path": prefix, "from": old, "to": new})
    return out


def _field_schema(name: str, field: Any) -> dict[str, Any]:
    ann = field.annotation
    entry: dict[str, Any] = {"description": field.description or ""}
    default = field.get_default(call_default_factory=True)
    entry["default"] = default
    args = getattr(ann, "__args__", ())
    if getattr(ann, "__origin__", None) is Literal:
        entry["type"] = "enum"
        entry["options"] = list(args)
    elif ann is bool:
        entry["type"] = "boolean"
    elif getattr(ann, "__origin__", None) is list:
        entry["type"] = "string[]"
        inner = getattr(args[0], "__args__", ()) if args else ()
        if getattr(args[0] if args else None, "__origin__", None) is Literal:
            entry["options"] = list(inner)
    elif any(getattr(a, "__origin__", None) is list for a in args):
        entry["type"] = "string[]"
    elif ann is int:
        entry["type"] = "integer"
    elif ann is float or (args and float in args):
        entry["type"] = "number"
    elif isinstance(ann, type) and issubclass(ann, BaseModel):
        entry["type"] = "object"
        entry["properties"] = {n: _field_schema(n, f) for n, f in ann.model_fields.items()}
        entry["default"] = default.model_dump() if isinstance(default, BaseModel) else default
    elif "dict" in str(ann):
        entry["type"] = "object"
    else:
        entry["type"] = "string"
    for m in field.metadata:
        if isinstance(m, Ge):
            entry["min"] = m.ge
        elif isinstance(m, Gt):
            entry["min"] = m.gt
            entry["exclusiveMin"] = True
        elif isinstance(m, Le):
            entry["max"] = m.le
        elif isinstance(m, Lt):
            entry["max"] = m.lt
            entry["exclusiveMax"] = True
    entry["nullable"] = bool(args) and type(None) in args
    return entry


def config_schema(bot_id: str) -> dict[str, dict[str, Any]]:
    """Dot-path schema (min/max/type/default/description) so Hermes knows the safe bounds."""
    schema: dict[str, dict[str, Any]] = {
        "instruments": {
            "type": "string[]",
            "options": list(SUPPORTED_INSTRUMENTS),
            "default": DEFAULTS[bot_id]["instruments"],
            "description": "Instrumen yang dipindai bot.",
        }
    }
    for sec, model in (
        ("risk", RiskConfig),
        ("filters", FiltersConfig),
        ("strategy", STRATEGY_MODELS[bot_id]),
        ("management", ManagementConfig),
    ):
        for name, field in model.model_fields.items():
            schema[f"{sec}.{name}"] = _field_schema(name, field)
    schema["risk.requireSL"]["readOnly"] = True
    schema["filters.allowPendingOrders"]["readOnly"] = True
    return schema


def schema_fingerprint() -> str:
    """Short hash of every built-in config schema, so a GET shows which schema is really running."""
    raw = json.dumps({b: config_schema(b) for b in BUILT_IN_BOTS}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def resolved_behaviour(cfg: BotConfig, eff: EffectiveConfig) -> dict[str, Any]:
    """What the effective config actually does where several keys overlap (read only)."""
    m, s = eff.management, eff.strategy
    sources: list[dict[str, Any]] = []
    if m.useBuiltInManagement:
        if cfg.botId == "trend_runner":
            sources.append({"source": "strategy.partialTpR", "trigger": f"{s.partialTpR} R"})
        elif cfg.botId == "mm_hunter":
            sources.append(
                {
                    "source": "strategy.abortAdxThreshold",
                    "trigger": "hanya saat informed-flow (ADX tinggi) dan sudah profit",
                }
            )
    if m.beEnabled:
        sources.append(
            {
                "source": "management.beEnabled",
                "trigger": f"{m.beTriggerValue} {m.beTriggerUnit}",
                "note": "hanya bila aturan bawaan tidak menghasilkan aksi pada siklus itu",
            }
        )
    # Only trend_runner has a profit-target BE of its own.
    always = m.beEnabled or (m.useBuiltInManagement and cfg.botId == "trend_runner")
    return {
        "breakEven": {"activeOnProfitTarget": always, "sources": sources},
        "scanning": {
            "instruments": list(cfg.instruments),
            "active": bool(cfg.instruments),
            "note": None
            if cfg.instruments
            else "instruments=[]: bot tidak memindai entry; posisi terbuka tetap dikelola",
        },
    }


def register_bot(bot_id: str, name: str, defaults: dict[str, Any], *, active: bool) -> None:
    """Add an imported bot, or change it. ``active`` False: deleted, only its name is kept so that
    old trades still say who made them."""
    BOT_NAMES[bot_id] = name
    BOT_SHORT[bot_id] = name[:10].strip()
    STRATEGY_MODELS[bot_id] = RuleStrategy
    DEFAULTS[bot_id] = defaults
    if active and bot_id not in BOT_IDS:
        BOT_IDS.append(bot_id)
    elif not active and bot_id in BOT_IDS:
        BOT_IDS.remove(bot_id)


def forget_custom_bots() -> None:
    """Back to the built-in bots only."""
    for registry in (BOT_NAMES, BOT_SHORT, STRATEGY_MODELS, DEFAULTS):
        for bot_id in [b for b in registry if is_custom(b)]:
            del registry[bot_id]  # type: ignore[attr-defined]
    BOT_IDS[:] = BUILT_IN_BOTS
