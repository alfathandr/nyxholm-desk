/** Kontrak bot Python, disalin dari klien web Nyxholm. */

export type PythonBotId = "mm_hunter" | "trend_runner" | `custom_${string}`;

/** `python_bot`: posisi salah satu bot yang belum tercatat pemiliknya. */
export type BotId = "ai_autopilot" | PythonBotId | "python_bot" | "manual";

export type BotExecutionMode = "off" | "live";

export type BotRunMode = Exclude<BotExecutionMode, "off">;

export type BotStatus = "OFF" | "SCANNING" | "IN_POSITION" | "COOLDOWN" | "PAUSED" | "DAY_HALTED" | "ERROR";

export interface BotSizingWarning {
  instrument: string;
  /** blocked: sinyal ditolak 24 jam terakhir; tight: SL maks < ATR M5; ok: aman/belum diketahui. */
  level: "ok" | "tight" | "blocked";
  minLot: number;
  minLotRiskPerPriceUnitUsd: number;
  riskPerTradeUsd: number;
  maxSlDistance: number;
  atrM5: number | null;
  /** Bagian sinyal 24 jam yang dipotong ke lot minimum atau ditolak karena ukuran lot. */
  signals24h?: number;
  atMinLotPct24h?: number | null;
  rejectedLotPct24h?: number | null;
  blockedSignals24h: number;
  lastRequiredRiskUsd: number | null;
  lastBlockedAt: string | null;
}

export interface BotAiAutopilot {
  enabled: boolean;
  blockedBy: string | null;
  lastError: string | null;
  /** Posisi terbuka yang sedang dipantau. Tidak ada = backend lama. */
  watching?: number;
  lastReviewAt?: string | null;
  /** Alasan AI belum meninjau sekarang (harga belum masuk, model jeda, ...). */
  waiting?: string | null;
  /** SL+ otomatis Autopilot ikut berjalan di posisi bot ini. */
  autoSlPlus?: boolean;
}

export interface BotSummary {
  botId: PythonBotId;
  botName: string;
  botEngine?: string;
  strategyVersion?: string;
  enabled: boolean;
  executionMode: BotExecutionMode;
  status: BotStatus;
  paused: boolean;
  activeInstruments: string[];
  /** Bot impor dari JSON. */
  custom?: boolean;
  /** Jadwal, misalnya `["Mon-Fri 14:00-23:00"]`. Kosong: jam bawaan strateginya. */
  activeHoursWib?: string[];
  /** Modal yang dipilih pengguna untuk bot ini. */
  capitalUsd?: number | null;
  openPositionsCount: number;
  todayRealizedPnlUsd: number;
  todayFloatingPnlUsd: number;
  todayTrades: number;
  /** Bulan berjalan (WIB). Opsional agar respons lama tanpa field ini tetap terbaca. */
  monthRealizedPnlUsd?: number;
  monthTrades?: number;
  monthStartAt?: string;
  monthStartAtWib?: string;
  /** Instrumen yang benar-benar dieksekusi bot saat ini. Tidak ada = backend lama. */
  executableInstruments?: string[];
  /** Alasan per instrumen yang tidak bisa dieksekusi (kunci = simbol). */
  nonExecutableReasons?: Record<string, string>;
  winRateToday: number | null;
  consecutiveLosses: number;
  cooldownUntil: string | null;
  dailyHalted: boolean;
  configRevision: number;
  lastCycleAt: string | null;
  lastSignalSummary: string | null;
  lastError: string | null;
  sizingWarnings?: BotSizingWarning[];
  /** AI Autopilot menjaga posisi bot ini. Tidak ada = backend lama (toggle disembunyikan). */
  aiAutopilot?: BotAiAutopilot;
  /** Order berstatus UNKNOWN yang menahan instrumennya. */
  orderHolds?: BotOrderHold[];
}

export interface BotOrderHold {
  clientOrderId: string;
  instrument: string;
  side: string;
  ageSeconds: number;
  reason: string;
  suspectedPositions: { positionId: string; volume: number; openPrice: number }[];
}

/** Bagian risiko dari setelan bot. */
export interface BotRisk {
  /** Kosong: lot dihitung dari risiko per trade. */
  fixedLot: number | null;
  adaptiveLot: boolean;
  riskPerTradeUsd: number;
  maxDailyLossUsd: number;
  maxPositionsPerInstrument: number;
  maxOpenPositions: number;
  maxConsecutiveLosses: number;
  cooldownSecondsAfterStreak: number;
  maxTradesPerHour: number;
  /** Modal pilihan pengguna. Hanya catatan, tidak dipakai menghitung. */
  capitalUsd: number | null;
  /** Saklar tiap batas. Angkanya tetap tersimpan saat mati. */
  enableRiskCap: boolean;
  enableDailyLossHalt: boolean;
  enablePositionLimit: boolean;
  enableLossStreakCooldown: boolean;
  enableTradesPerHour: boolean;
}
export type BotRiskPatch = Partial<BotRisk>;
export interface BotConfig {
  risk: BotRisk;
  filters: {
    activeHoursWib: string[];
    /** Entry baru ditahan di sekitar rilis berita berdampak tinggi. */
    pauseOnNews: boolean;
    newsMinutesBefore: number;
    newsMinutesAfter: number;
  };
}
export interface BotConfigPatch {
  risk?: BotRiskPatch;
  filters?: Partial<BotConfig["filters"]>;
}

/** Aturan bot impor, seperti yang tersimpan di server. */
export type BotDefinition = Record<string, unknown>;
export interface CustomBot {
  botId: `custom_${string}`;
  botName: string;
  definition: BotDefinition;
  /** Aturan dalam bahasa biasa. */
  summary: string[];
  /** false: aturannya tidak bisa dibaca lagi oleh versi server ini. */
  usable: boolean;
  createdAt: string;
  updatedAt: string;
}
export interface CustomBots {
  items: CustomBot[];
  maxBots: number;
  maxActive: number;
  activeCount: number;
}
export interface CustomGuide {
  text: string;
  examples: BotDefinition[];
}
export interface CustomCheck {
  name: string;
  note: string;
  definition: BotDefinition;
  summary: string[];
}

/** `POST /python-bots/{botId}/backtest`. Server memakai setelan bot yang tersimpan, dan `config` hanya berlaku di permintaan ini. */
export interface BacktestBody {
  instrument: string;
  fromTs?: string;
  toTs?: string;
  /** Dalam satuan harga. Tanpa ini server memakai 2 pip. */
  assumedSpread?: number;
  maxHoldMinutes?: number;
  config?: Record<string, unknown>;
}
export interface BacktestTrade {
  side: "buy" | "sell";
  entry: number;
  stopLoss: number;
  takeProfit: number | null;
  exitPrice: number;
  outcome: "tp" | "sl" | "timeout";
  heldMinutes: number;
  openedAt: string;
}
export interface BacktestResult {
  botId: string;
  instrument: string;
  trades: number;
  /** Terlama dulu, maksimum 50. */
  sample: BacktestTrade[];
}

export type ReplayDays = 7 | 14 | 30;
export interface ReplayTrade extends Omit<BacktestTrade, "outcome"> {
  outcome: "tp" | "sl" | "timeout" | "bot" | "open";
  volume: number;
  rMultiple: number;
  pnlUsd: number;
  closedAt: string;
}
export interface ReplayBucket {
  key: string;
  label: string;
  trades: number;
  wins: number;
  losses: number;
  winRate: number | null;
  netPnlUsd: number;
  avgPnlUsd: number | null;
  expectancyR: number | null;
  profitFactor: number | null;
  sufficientSample: boolean;
}
export interface ReplayHighlightItem {
  key: string;
  label: string;
  trades: number;
  winRate: number | null;
  netPnlUsd: number;
  expectancyR: number | null;
  lowSample: boolean;
}
export interface ReplayHoldingStats {
  avgMinutes: number;
  avgWinMinutes: number | null;
  avgLossMinutes: number | null;
  avgMfeR: number;
  avgMaeR: number;
  maxWinStreak: number;
  maxLossStreak: number;
}
export interface ReplayAnalytics {
  byMarketCondition: ReplayBucket[];
  byVolatility: ReplayBucket[];
  bySession: ReplayBucket[];
  byDayOfWeek: ReplayBucket[];
  byHourWib: ReplayBucket[];
  bySide: ReplayBucket[];
  byOutcome: ReplayBucket[];
  holding: ReplayHoldingStats;
  highlights: {
    bestMarketCondition: ReplayHighlightItem | null;
    worstMarketCondition: ReplayHighlightItem | null;
    bestVolatility: ReplayHighlightItem | null;
    bestSession: ReplayHighlightItem | null;
    bestDayOfWeek: ReplayHighlightItem | null;
    worstDayOfWeek: ReplayHighlightItem | null;
    bestHoursWib: ReplayHighlightItem[];
    bestSide: ReplayHighlightItem | null;
    notes: string[];
  };
}
export interface ReplayResult {
  botId: string;
  instrument: string;
  days: number;
  trades: number;
  /** Alasan tidak ada hasil. */
  note?: string;
  /** Jumlah menit yang dilewati per kode alasan, terbanyak dulu. */
  skipReasonBreakdown?: Record<string, number>;
  summary?: {
    n: number;
    winRate: number | null;
    netPnlUsd: number | null;
    profitFactor: number | null;
    maxDrawdownUsd: number | null;
    expectancyR: number | null;
    sufficientSample: boolean;
  };
  /** Per hari WIB. */
  daily?: { day: string; trades: number; pnlUsd: number }[];
  /** Analisa kondisi market, volatilitas, sesi, hari, jam WIB, arah, dan hasil. */
  analytics?: ReplayAnalytics | null;
  /** 50 trade terakhir, terlama dulu. */
  sample?: ReplayTrade[];
  configRevision?: number;
  assumedSpread?: number;
  from?: string;
  to?: string;
  testedAt?: string;
  costs?: TestCosts & {
    grossPnlUsd: number;
    commissionUsd: number;
    slippageUsd: number;
    /** Trade yang melewati pergantian hari broker. Swap-nya tidak diketahui. */
    overnightTrades: number;
  };
  periods?: TestPeriods;
  /** Trade sungguhan bot ini sejak awal rentang uji. */
  live?: {
    verdict: "few_trades" | "in_line" | "below" | "above";
    results: TestStats;
    /** Yang berjalan dengan setelan selain yang diuji. */
    otherSettings: number;
  } | null;
}
/** Hasil dalam R. 1R adalah rugi bila Stop Loss awal kena. */
export interface TestStats {
  trades: number;
  wins: number;
  losses: number;
  winRate: number | null;
  /** Rentang win rate yang masih mungkin dengan jumlah trade ini. */
  winRateCI95: [number, number] | null;
  expectancyR: number | null;
  netR: number;
  profitFactor: number | null;
  sufficientSample: boolean;
  minSample: number;
}
export interface TestCosts {
  commissionPerLotUsd: number;
  commissionSource: "live" | "fallback" | null;
  /** Null selama trade yang kena Stop Loss belum cukup untuk mengukurnya. */
  stopSlippage: number | null;
  slippageSample: number;
  slippageMinSample: number;
}
export type PeriodVerdict = "few_trades" | "both_positive" | "only_first" | "only_second" | "both_negative";
export interface TestPeriods {
  splitAt: string;
  first: TestStats;
  second: TestStats;
  verdict: PeriodVerdict;
}
export interface ReplayRecord {
  id: number;
  testedAt: string;
  instrument: string;
  days: number;
  configRevision: number | null;
  trades: number;
  winRate: number | null;
  expectancyR: number | null;
  netPnlUsd: number | null;
  profitFactor: number | null;
  maxDrawdownUsd: number | null;
  sufficientSample: boolean;
  periods: PeriodVerdict | null;
}
export interface ReportGroup extends TestStats {
  key: string;
}
export interface ReportPart<K extends string> {
  total: TestStats;
  periods: TestPeriods;
  groups: Record<K, ReportGroup[]>;
}
export interface SignalReport {
  instrument: string;
  days: number;
  testedAt: string;
  from: string;
  to: string;
  assumedSpread: number;
  costs: TestCosts;
  /** Rekomendasi Entry. */
  entry: ReportPart<"session">;
  /** Pola A dan A+. Kelompok `grade` juga memuat `low`: pola yang tidak lolos penilaian. */
  patterns: ReportPart<"grade" | "timeframe" | "session" | "kind">;
}
export interface SignalReportView {
  running: ReplayView["running"];
  error: string | null;
  reports: SignalReport[];
  limitations: string[];
}
export interface ReplayView {
  running: { botId: string; instrument: string; days: number; phase: "candle" | "uji"; progress: number } | null;
  result: ReplayResult | null;
  error: string | null;
  /** Uji yang tersimpan, terbaru dulu. */
  history: ReplayRecord[];
  limitations: string[];
}

export interface BotsOverview {
  engineMode: string;
  activeInstrument: string;
  killSwitchActive: boolean;
  coordination?: Record<string, unknown>;
  items: BotSummary[];
}

export interface BotInstrumentToggleResult {
  instrument: string;
  enabled: boolean;
  /** Daftar instrumen aktif setelah perubahan. */
  instruments: string[];
  changed: boolean;
  tradableNow: boolean;
  note?: string;
}

export interface BotAuditItem {
  id: string;
  botId: string;
  botName: string;
  instrument: string | null;
  eventType: string;
  mode: string | null;
  skipReason: string | null;
  message: string | null;
  payload: Record<string, unknown> | null;
  createdAt: string;
}

export type BotMarkerKind = "entry" | "exit" | "partial" | "pyramid" | "sltp";

export interface BotChartMarker {
  id: string;
  botId: string;
  botName: string;
  kind: BotMarkerKind;
  side: "buy" | "sell";
  price: string;
  time: string;
  label?: string | null;
  positionId?: string | null;
  entryReason?: string | null;
  spreadAtEntry?: number | null;
  regimeSnapshot?: Record<string, unknown> | null;
  configRevision?: number | null;
  pyramidLayer?: number | null;
}

/** Satu titik harga tempat aturan otomatis bertindak (docs/python-bots.md 4.7). */
export interface ExitLevel {
  kind: "partial" | "partial_skipped" | "be" | "sl_plus" | "trail" | "runner";
  price: number;
  newStopLoss: number | null;
  closeVolume: number | null;
  done: boolean;
  /** Bergantung ATR, candle atau swing: titiknya masih bisa bergeser. */
  estimated: boolean;
}

export interface BotChartPosition {
  positionId: string;
  botId: string;
  botName: string;
  shortName?: string | null;
  side: "buy" | "sell";
  volume: string;
  openPrice: string;
  stopLoss: string | null;
  takeProfit: string | null;
  slState: "initial" | "be_plus" | "trailing";
  pyramidLayer: number | null;
  floatingPnlUsd: number | null;
  rMultiple: number | null;
  entryReason?: string | null;
  regimeSnapshot?: Record<string, unknown> | null;
  openedAt?: string | null;
  holdSeconds?: number | null;
  configRevision?: number | null;
  spreadAtEntry?: number | null;
  /** null = data pasar belum siap; [] = tidak ada aturan BE/SL+/partial yang aktif. */
  exitPlan?: ExitLevel[] | null;
  /** Dilengkapi web dari posisi broker yang sama (mata uang akun), bukan dari engine bot. */
  swap?: string | null;
  commission?: string | null;
}

export interface BotChartActivity {
  instrument: string;
  /** Titik otomatis posisi yang dikelola AI Autopilot, per position id. */
  exitPlans?: Record<string, ExitLevel[]> | null;
  markers: BotChartMarker[];
  positions: BotChartPosition[];
}

export interface WatchChartBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

export interface WatchChartResponse {
  instrument: string;
  timeframe: string;
  active: boolean;
  available: boolean;
  reason: string | null;
  bars: WatchChartBar[];
  quote: { bid: number; ask: number; at: number } | null;
}

/** Trade tertutup bot Python, dengan SL awal sehingga R bisa dihitung. */
export interface BotTrade {
  id: string;
  positionId: string;
  botId: PythonBotId;
  botName: string;
  instrument: string;
  mode: BotRunMode;
  side: "buy" | "sell";
  volume: number;
  entryPrice: number;
  exitPrice: number | null;
  initialSl: number;
  finalSl: number | null;
  initialTp: number | null;
  finalTp: number | null;
  slState: string | null;
  durationSeconds: number | null;
  netPnlUsd: number;
  contractSize: number;
  exitReason: string;
  openedAt: string;
  closedAt: string;
}

export interface BotExposure {
  items: { instrument: string; totalLots: number; netLots: number; riskToSlUsd: number; unprotectedPositions: number }[];
  /** Null berarti tanpa batas. */
  limits: { maxCombinedInstrumentRiskUsd: number | null; maxTotalOpenPositionsAllBots: number | null };
}
