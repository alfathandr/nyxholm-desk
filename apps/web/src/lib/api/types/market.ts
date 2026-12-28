import type { TradingAccount, TradingOrder, TradingPosition, TradingQuote, TradingStatus, TradingTimeframe } from "./trading";
import type { TradingAutopilotState } from "./autopilot";

export interface TradingOrderBookLevel {
  price: string;
  size: string;
  total: string;
  notionalUsd: string;
  depthPct: number;
  isWall: boolean;
}

export interface TradingOrderBookWall {
  price: string;
  size: string;
  notionalUsd: string;
}

export interface TradingOrderBookWhaleWall {
  side: "bid" | "ask";
  price: string;
  exchangePrice: string;
  zoneLow: string;
  zoneHigh: string;
  size: string;
  notionalUsd: string;
  strengthRatio: number;
}

export interface TradingOrderBookResponse {
  supported: boolean;
  instrument: string;
  source: string | null;
  sourceSymbol: string | null;
  timestamp: string;
  midPrice: string | null;
  spread: string | null;
  exnessBasis: string | null;
  bidVolumeTotal: string;
  askVolumeTotal: string;
  imbalancePct: number;
  topBidWall: TradingOrderBookWall | null;
  topAskWall: TradingOrderBookWall | null;
  whaleWalls?: TradingOrderBookWhaleWall[];
  bids: TradingOrderBookLevel[];
  asks: TradingOrderBookLevel[];
  error: string | null;
}

export interface TradingKillSwitchResetResult {
  haltActive: boolean;
  wasActive: boolean;
  previousReason?: string | null;
  timestamp: string;
}

export interface TradingWsMessage {
  type: "status" | "tick" | "extra_tick" | "trading" | "ping" | "autopilot_state" | "error";
  status?: TradingStatus;
  quote?: TradingQuote;
  account?: TradingAccount;
  positions?: TradingPosition[];
  orders?: TradingOrder[];
  autopilot?: TradingAutopilotState;
  /** Candle sebelumnya dan yang berjalan per timeframe, disusun engine dari setiap tick: [time, o, h, l, c]. */
  bars?: Partial<Record<TradingTimeframe, [number, number, number, number, number][]>>;
  /** Berubah bila candle lama tidak berlaku lagi (ganti akun, engine menyala ulang). */
  barsEpoch?: number;
}

/** Spesifikasi kontrak dan jam pasar dari `GET /python-bots/instruments/specs`. */
export interface InstrumentSpec {
  instrument: string;
  displayName: string;
  digits: number;
  tickSize: number;
  contractSize: number;
  centContractSize: number | null;
  /** Mata uang gerak harga. USDJPY bergerak dalam yen, sisanya dalam dolar. */
  quoteCurrency: string;
  volumeMin: number;
  volumeMax: number;
  volumeStep: number;
  maxLotDefault: number;
  marketHours: { isOpen: boolean | null; is24x7: boolean; reason: string | null };
}
export interface InstrumentSpecsResponse {
  accountProfile: string;
  items: InstrumentSpec[];
}

export interface OriginKpis {
  origin: "all" | "ai" | "manual";
  trades: number;
  wins: number;
  losses: number;
  winRatePct: string;
  realizedPnl: string;
  profitFactor: string | null;
  cumulativeNetPnl: { timestamp: string; cumulativeNetPnl: string }[];
}
/** Ringkasan satu season, uang dalam mata uang akun. */
export interface PerformanceSummary {
  mode: "none" | "real";
  currency: string;
  periodStartAt: string;
  equity: string;
  deposits: string;
  withdrawals: string;
  realizedPnl: string;
  floatingPnl: string;
  tradingPnl: string;
  portfolioGrowthPct: string;
  trueMaxDrawdownPct: string;
  equityCurve: { timestamp: string; balance: string; equity: string; isLive?: boolean }[];
  cumulativeNetPnl: { timestamp: string; cumulativeNetPnl: string; isLive?: boolean }[];
  kpis?: OriginKpis;
  updatedAt: string;
}

export interface DeskEvent {
  id: string;
  ts: string;
  /** "YYYY-MM-DD HH:mm:ss WIB". */
  tsWib: string;
  instrument: string;
  category: string;
  event: string;
  severity: string;
  renderedMessage: string;
  /** "sent", "failed", atau alasan tidak dikirim. */
  waDeliveryStatus?: string;
  createdAt: number;
}
