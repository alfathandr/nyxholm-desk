/** Kontrak REST trading, disalin dari skema OpenAPI Nyxholm. Uang, harga, dan lot berupa string desimal. */
import type { TradingChartStructures } from "./autopilot";

/** `none`: belum ada akun Exness yang terhubung. */
export type TradingMode = "none" | "real";

export type TradingSide = "buy" | "sell";

export type TradingAccountType = "standard" | "standard_cent" | "pro" | "raw_spread" | "zero" | "unknown";

export interface TradingMarketHours {
  instrument: string;
  isOpen: boolean;
  is24x7: boolean;
  status: "open" | "maintenance_caution" | "closed_daily_break" | "closed_weekend";
  reason?: string | null;
  nextTransitionUtc?: string | null;
}

export interface TradingQuote {
  instrument: string;
  /** Decimal string Bid price */
  bid: string;
  /** Decimal string Ask price */
  ask: string;
  /** Live spread dalam quote price units (legacy alias) */
  spreadUsd: string;
  /** Live spread dalam quote price units (ask - bid) */
  spreadPrice?: string | null;
  /** Biaya spread aktual dalam USD pada reference lot */
  spreadCostUsd?: string | null;
  /** Reference lot size untuk spreadCostUsd */
  spreadCostLot?: string | null;
  /** Median spread 30 menit terakhir dalam satuan harga instrumen */
  medianSpreadPrice?: string | null;
  /** Rasio spread saat ini terhadap median spread */
  spreadRatio?: number | null;
  /** Legacy spread dalam points (ask - bid) / 10^-point_digits */
  spreadPoints: string;
  sourceTimestamp: string;
  observedAt: string;
  ageMs: number;
  isStale: boolean;
}

export interface TradingStatus {
  mode: TradingMode;
  instrument: string;
  supportedInstruments?: string[];
  exnessConnected: boolean;
  exnessAccessPoint?: string | null;
  marketFeedSource: "exness_ws" | "simulated_fallback" | "disconnected";
  realAccountConfigured: boolean;
  autopilotPhase: "off" | "active" | "winding_down";
  haltActive: boolean;
  haltReason?: string | null;
  quote?: TradingQuote;
  marketHours?: TradingMarketHours;
}

export interface TradingAccount {
  mode: TradingMode;
  accountType: TradingAccountType;
  currency: string;
  /** Account currency units per USD, when available */
  accountUnitsPerUsd?: string;
  contractSize?: string;
  leverage: number;
  balance: string;
  equity: string;
  usedMargin: string;
  freeMargin: string;
  /** Null saat usedMargin = 0 */
  marginLevelPct?: string | null;
  floatingPnl: string;
  realizedPnlToday: string | null;
  dailyDrawdownPct: string;
  dailyProfitPct: string;
  marginCallLevelPct: string;
  stopOutLevelPct: string;
  openPositionsCount: number;
  revision: number;
  updatedAt: string;
}

export interface TradingCandle {
  /**
   * Unix epoch seconds (UTC) untuk Lightweight Charts
   */
  time: number;
  open: string;
  high: string;
  low: string;
  close: string;
  volume?: string;
}

export interface TradingDailyPivot {
  /** Previous completed Exness trading day (UTC) */
  sourceDay: string;
  p: string;
  r1: string;
  r2: string;
  r3: string;
  s1: string;
  s2: string;
  s3: string;
}

export interface TradingCalendarEvent {
  source: "BLS" | "BEA" | "Fed";
  name: string;
  /**
   * Scheduled release as UTC Unix seconds
   */
  time: number;
}

export interface TradingEconomicCalendar {
  status: "fresh" | "partial" | "stale" | "unavailable";
  events: TradingCalendarEvent[];
}

export interface TradingCandlesResponse {
  instrument: string;
  timeframe: "M1" | "M5" | "M15" | "H1" | "H4";
  source: string;
  dailyPivot?: TradingDailyPivot;
  economicCalendar?: TradingEconomicCalendar;
  items: TradingCandle[];
}

export interface TradingScaleOut {
  targetPrice: string;
  closeVolume: string;
  moveSlToBe: boolean;
}

export interface TradingPosition {
  id: string;
  mode: TradingMode;
  instrument: string;
  side: TradingSide;
  volume: string;
  openPrice: string;
  currentPrice: string;
  stopLoss?: string | null;
  takeProfit?: string | null;
  floatingPnl: string | null;
  commission: string;
  swap: string;
  usedMargin: string;
  sltpOrderId?: string | null;
  comment?: string | null;
  openedAt: string;
  /**
   * Who opened the position (origin registry). MANUAL and EXTERNAL are protected from AI changes.
   */
  origin?: "AI_AUTOPILOT" | "MANUAL" | "EXTERNAL_MCP" | "EXTERNAL" | "PYTHON_BOT" | null;
  /** Jarak Trailing Stop yang dijalankan engine. Null bila tidak dipasang. */
  trailingDistance?: string | null;
  /** Target ambil profit parsial (TP1) yang dijalankan engine. Null bila tidak dipasang. */
  scaleOut?: TradingScaleOut | null;
  /** Owner permission for the Python Ratchet to manage this MANUAL/EXTERNAL position. */
  manualRatchetAllowed?: boolean | null;
  /** Pemilik posisi menurut engine. Gateway membuangnya, lihat lib/desk/owners.ts. */
  botId?: string | null;
  botName?: string | null;
}

export interface TradingPositionsResponse {
  mode: TradingMode;
  items: TradingPosition[];
}

export interface TradingOpenPositionRequest {
  instrument: string;
  side: TradingSide;
  /** Lot XAU/USD (string desimal, mis. 0.05) */
  volume: string;
  /** Order manual boleh tanpa Stop Loss. */
  stopLoss?: string | null;
  takeProfit?: string | null;
  deviationPoints?: number;
  comment?: string;
}

export interface TradingOrder {
  id: string;
  mode: TradingMode;
  positionId?: string | null;
  instrument: string;
  orderType: "limit" | "stop" | "sltp";
  state: "pending_new" | "placed" | "filled" | "cancelled" | "rejected";
  side?: TradingSide;
  volume?: string | null;
  price?: string | null;
  stopLoss?: string | null;
  takeProfit?: string | null;
  comment?: string | null;
  createdAt: string;
  updatedAt?: string | null;
}

export interface TradingOrdersResponse {
  mode: TradingMode;
  items: TradingOrder[];
}

export interface TradingPlaceOrderRequest {
  instrument: string;
  orderType: "limit" | "stop" | "sltp";
  side?: TradingSide;
  volume?: string;
  price?: string;
  positionId?: string;
  stopLoss?: string | null;
  takeProfit?: string | null;
  comment?: string;
}

export interface TradingModifyOrderRequest {
  price?: string | null;
  stopLoss?: string | null;
  takeProfit?: string | null;
}

export interface TradingOperationAck {
  operationId: string;
  clientRequestId?: string | null;
  status: "accepted" | "confirmed" | "rejected" | "failed";
  mode: TradingMode;
  positionId?: string | null;
  orderId?: string | null;
  message?: string | null;
  /** Kode penolakan broker, misalnya "REQUOTE". */
  reasonCode?: string | null;
}

export interface TradingHistoryItem {
  id: string;
  mode: TradingMode;
  kind: "open" | "close" | "sl" | "tp" | "stop_out" | "balance" | "swap_fee" | "commission" | "cancelled" | "rejected";
  positionId?: string | null;
  orderId?: string | null;
  instrument: string;
  side?: TradingSide;
  volume: string;
  entryPrice?: string | null;
  exitPrice?: string | null;
  spreadUsd?: string | null;
  spreadPoints?: string | null;
  commission: string;
  swap: string;
  netPnl: string;
  reason?: string | null;
  timestamp: string;
  /** Trade direction = side of the OPENING deal. Exness reports a SELL position's closing deal as BUY, so `side` on a close deal is the raw broker deal side. */
  direction?: TradingSide | null;
  /** Where `direction` came from: open_deal | registry | position | close_inverted | unknown. `close_inverted` means only the close deal side was known. */
  directionSource?: string | null;
  exitReason?: TradingExitReason | null;
  /** Who closed the position (close deals only): broker | ai | bot | manual | system | unknown. */
  origin?: string | null;
  /** Volume-weighted average exit price over every closing fill of the position. */
  vwapExit?: string | null;
  /**
   * Who opened the position (origin registry).
   */
  positionOrigin?: "AI_AUTOPILOT" | "MANUAL" | "EXTERNAL_MCP" | "EXTERNAL" | "PYTHON_BOT" | null;
  /** Pemilik posisi menurut engine. Gateway membuangnya, lihat lib/desk/owners.ts. */
  botId?: string | null;
  botName?: string | null;
}

export type TradingExitReason =
  | "SL_HIT"
  | "SL_PLUS_HIT"
  | "BE_HIT"
  | "TP_PARTIAL"
  | "TP_HIT"
  | "AI_CLOSE"
  | "MANUAL_CLOSE"
  | "BOT_CLOSE"
  | "STOP_OUT"
  | "KILL_SWITCH"
  | "UNKNOWN";

export type CloseWhich = "all" | "profit" | "loss";
export interface CloseManyResult {
  which: CloseWhich;
  closed: string[];
  failed: { positionId: string; reason: string }[];
  /** Posisi tanpa harga terkini, jadi untung ruginya tidak bisa dipastikan dan tidak ikut ditutup. */
  unpriced: string[];
}
export interface TradingPastOrder {
  id: string;
  positionId?: string | null;
  orderType: "market" | "limit" | "stop" | "sltp";
  state: string;
  side?: TradingSide | null;
  instrument?: string | null;
  volume?: string | null;
  price?: string | null;
  stopLoss?: string | null;
  takeProfit?: string | null;
  reason?: string | null;
  createdAt?: string | null;
  finishedAt?: string | null;
}
export interface TradingPastOrders {
  items: TradingPastOrder[];
  nextCursor?: string | null;
}
/** Syarat instrumen dari Exness. Kolom yang tidak dikirim broker bernilai null. */
export interface InstrumentConditions {
  instrument: string;
  symbol: string;
  description: string | null;
  marginCurrency: string | null;
  execMode: string | null;
  tradeMode: string | null;
  marginPercent: string | number | null;
  contractSize: string | number | null;
  volumeMin: string | number | null;
  volumeMax: string | number | null;
  volumeStep: string | number | null;
  swapLong: string | number | null;
  swapShort: string | number | null;
  commission: unknown;
  higherMarginNow: boolean | null;
  /** Yang sedang berjalan atau akan datang, terurut. `leverage` adalah batas selama margin tinggi. */
  higherMarginPeriods: { startsAt: string; endsAt: string; leverage: number | string | null }[];
}
/** Alarm berbunyi sekali saat harga bid sampai, juga saat aplikasi tertutup. */
export interface PriceAlarm {
  id: string;
  instrument: string;
  price: string;
  direction: "above" | "below";
  createdAt: string;
  triggeredAt: string | null;
  triggeredPrice: string | null;
}
export interface AlarmsView {
  items: PriceAlarm[];
  /** Batas level margin yang diperingatkan. Null berarti mati. */
  marginLevelPct: number | null;
}
/** Pengaturan akun Exness dari Account API. */
export interface ExnessAccountInfo {
  isDemo: boolean | null;
  accountType: string | null;
  accountName: string | null;
  createdAt: string | null;
  currency: string | null;
  leverage: number | string | null;
  marginCallLevel: number | string | null;
  stopOutLevel: number | string | null;
  tradeMode: string | null;
  accountStatus: string | null;
  executionMode: string | null;
  requestLimits: { operation: string | null; limit: number | null; windowSeconds: number | null }[];
}

export interface TradingHistoryResponse {
  mode: TradingMode;
  items: TradingHistoryItem[];
  nextCursor?: string | null;
}

export interface TradingInstrumentRiskLimits {
  instrument: string;
  maxLotPerTrade: string;
  maxSpreadPrice?: string | null;
  maxSpreadCostUsd?: string | null;
  maxEntryDriftPrice?: string | null;
  maxChasePrice?: string | null;
  minRoomToTargetPrice?: string | null;
  allowPendingOrders: boolean;
  /** Total lot terbuka maksimal, termasuk pending order. */
  maxTotalLots?: string | null;
  /**
   * Override per-instrumen; null = ikut nilai global. Lantai SL anti-noise: ruang SL efektif >= minSlSpreadMultiplier x spread live. 0 = nonaktif.
   */
  minSlSpreadMultiplier?: number | null;
  /**
   * Override per-instrumen; null = ikut nilai global. Lantai SL anti-noise: ruang SL efektif >= minSlAtrMultiplier x ATR (timeframe minSlAtrTimeframe). 0 = nonaktif.
   */
  minSlAtrMultiplier?: number | null;
  /**
   * Override per-instrumen; null = ikut nilai global. Timeframe ATR untuk lantai SL: M5 atau M15.
   */
  minSlAtrTimeframe?: "M5" | "M15" | null;
  /**
   * Override per-instrumen; null = ikut nilai global. R:R live minimum pada entry live saat TP terpasang. 0 = nonaktif.
   */
  minLiveRr?: number | null;
  /** Override per-instrumen; null = ikut nilai global. true: AI llm_timeout langsung membatalkan armed plan (tanpa revalidasi Python). */
  blockArmedOnLlmTimeout?: boolean | null;
}

export type AccountLimit = "openPositions" | "lotPerTrade" | "totalLots" | "spread";
export interface TradingRiskLimits {
  /** Selalu true di safety belt */
  requireStopLoss: boolean;
  maxLotPerTrade: string;
  maxOpenPositions: number;
  /** Batas posisi terbuka semua bot dan manual. */
  maxTotalPositions?: number;
  /** Batas rugi harian dalam USD ($) */
  maxDailyLossUsd: string;
  maxQuoteAgeMs: number;
  /** Batas spread price legacy alias */
  maxSpreadUsd?: string | null;
  /** Batas risiko SL maksimal per posisi dalam USD ($) */
  maxRiskPerTradeUsd?: string | null;
  /** Plafon risiko per trade dalam persen equity (kosong = mati) */
  maxRiskPctOfEquity?: string | null;
  /** Batas entry drift legacy alias */
  maxEntryDriftUsd?: string | null;
  activeInstrument?: string | null;
  /** Batas yang dimatikan pemilik akun. Angkanya tetap tersimpan. Dua batas lain mati lewat nilainya: rugi harian 0 dan risiko per trade kosong. */
  disabledLimits?: AccountLimit[];
  /** Batas spread maksimal dalam quote price units */
  maxSpreadPrice?: string | null;
  /** Batas biaya spread maksimal dalam USD ($) */
  maxSpreadCostUsd?: string | null;
  /** Batas entry drift maksimal dalam quote price units */
  maxEntryDriftPrice?: string | null;
  /** Batas chase maksimal untuk armed plan dalam quote price units */
  maxChasePrice?: string | null;
  /** Ruang minimal ke S/R terdekat dalam quote price units */
  minRoomToTargetPrice?: string | null;
  /** Izinkan AI Autopilot memasang pending limit/stop order */
  allowPendingOrders?: boolean;
  /**
   * Mode ukuran risiko per trade (bucket tetap atau persen ekuitas)
   */
  riskMode?: "FIXED_BUCKET" | "PERCENT_EQUITY";
  /** Nilai risiko per trade sesuai riskMode */
  riskValue?: string;
  /**
   * Profil kurva ratchet (R = kelipatan risiko awal, AUTO/USD/USC = nominal uang)
   */
  ratchetProfile?: "AUTO" | "USD" | "USC" | "R";
  /**
   * Ambang profit puncak (dalam R) sebelum ratchet mulai mengunci SL
   */
  breathingR?: number;
  /** Daftar pasangan [peak, lock] custom untuk kurva ratchet */
  ratchetSteps?: number[][] | null;
  /** Ambang profit nominal uang untuk mode big runner */
  bigRunnerMoney?: string | null;
  /**
   * Ambang profit (dalam R) untuk mode big runner
   */
  bigRunnerR?: number;
  /**
   * Armed Executor gate. Lantai SL anti-noise: ruang SL efektif >= minSlSpreadMultiplier x spread live. 0 = nonaktif.
   */
  minSlSpreadMultiplier?: number;
  /**
   * Armed Executor gate. Lantai SL anti-noise: ruang SL efektif >= minSlAtrMultiplier x ATR (timeframe minSlAtrTimeframe). 0 = nonaktif.
   */
  minSlAtrMultiplier?: number;
  /**
   * Armed Executor gate. Timeframe ATR untuk lantai SL: M5 atau M15.
   */
  minSlAtrTimeframe?: "M5" | "M15";
  /**
   * Armed Executor gate. R:R live minimum pada entry live saat TP terpasang. 0 = nonaktif.
   */
  minLiveRr?: number;
  /** Armed Executor gate. true: AI llm_timeout langsung membatalkan armed plan (tanpa revalidasi Python). */
  blockArmedOnLlmTimeout?: boolean;
  instruments?: {
    [key: string]: TradingInstrumentRiskLimits;
  };
}

/** Field yang tidak dikirim tidak berubah. Lot berlaku untuk `activeInstrument` di isi ini, tanpa mengganti instrumen aktif. */
export type TradingRiskLimitsUpdate = Partial<
  Pick<
    TradingRiskLimits,
    "maxDailyLossUsd" | "maxRiskPerTradeUsd" | "maxOpenPositions" | "maxTotalPositions" | "maxLotPerTrade" | "riskMode" | "riskValue" | "disabledLimits"
  >
> & { activeInstrument?: string; maxTotalLots?: string };

export interface TradingKillSwitchResult {
  autopilotState: "OFF";
  haltActive: boolean;
  closedPositions: number;
  cancelledOrders: number;
  errors?: string[];
  timestamp: string;
}

export interface TradingWsTicket {
  ticket: string;
  expiresAt: string;
}

export type TradingTimeframe = TradingCandlesResponse["timeframe"];

/** Respons candle asli juga membawa analisa struktur, yang belum ada di skema OpenAPI. */
export type TradingCandlesWithStructures = TradingCandlesResponse & { structures?: TradingChartStructures | null };
