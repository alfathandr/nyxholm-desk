import type { TradingHistoryItem } from "./trading";

export type JournalFlag =
  | "NO_STOP"
  | "SL_WIDENED"
  | "GAVE_BACK"
  | "BIG_LOSS"
  | "FEES_ATE"
  | "CUT_SHORT"
  | "GOOD_R"
  | "QUICK_REENTRY";
/** Titik terjauh yang pernah dicapai harga selama posisi terbuka. */
export interface JournalReach {
  price: string;
  money: string | null;
  r: number | null;
}
export interface JournalTrade {
  positionId: string;
  instrument: string;
  side: "buy" | "sell";
  volume: string;
  entryPrice: string | null;
  exitPrice: string | null;
  openedAt: string | null;
  closedAt: string;
  durationSeconds: number | null;
  gross: string;
  commission: string;
  swap: string;
  net: string;
  exitReason: NonNullable<TradingHistoryItem["exitReason"]>;
  /** Berapa kali posisi ini ditutup. Lebih dari satu berarti ditutup bertahap. */
  closes: number;
  origin: string;
  botId: string;
  botName: string;
  entryReason: string | null;
  firstStopLoss: string | null;
  firstTakeProfit: string | null;
  lastStopLoss: string | null;
  lastTakeProfit: string | null;
  r: number | null;
  best: JournalReach | null;
  worst: JournalReach | null;
  /** Server melihat posisi ini sejak awal. */
  watched: boolean;
  session: "asia" | "london" | "ny" | "off_hours";
  flags: JournalFlag[];
  note: string;
  rating: number | null;
  tags: string[];
}
export interface JournalChange {
  at: string;
  field: "sl" | "tp" | "volume";
  from: string | null;
  to: string | null;
}
export type JournalDetail = JournalTrade & { changes: JournalChange[] };

export type GroupName = "bot" | "instrument" | "side" | "session" | "weekday" | "hour" | "exit" | "tag";
export interface JournalGroup {
  key: string;
  trades: number;
  wins: number;
  net: string;
  averageR: number | null;
  winRate?: number | null;
  profitFactor?: number | null;
  expectancy?: string | null;
  maxDrawdown?: string;
}
export interface JournalHeatCell {
  weekday: "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun";
  hour: string;
  trades: number;
  wins: number;
  net: string;
}
export interface JournalExcursionPoint {
  positionId: string;
  instrument: string;
  side: "buy" | "sell";
  net: string;
  r: number | null;
  maeR: number | null;
  mfeR: number | null;
  maeMoney: string | null;
  mfeMoney: string | null;
}
export interface JournalExcursion {
  count: number;
  countR: number;
  avgMaeWinR: number | null;
  avgMfeWinR: number | null;
  avgMaeLossR: number | null;
  avgMfeLossR: number | null;
  avgCapturePct: number | null;
  gaveBackCount: number;
  points: JournalExcursionPoint[];
}
export interface JournalSummary {
  trades: number;
  wins: number;
  losses: number;
  net: string;
  gross: string;
  commission: string;
  swap: string;
  winRate: number | null;
  profitFactor: number | null;
  expectancy: string | null;
  averageWin: string | null;
  averageLoss: string | null;
  averageR: number | null;
  tradesWithR: number;
  largestWin: string | null;
  largestLoss: string | null;
  maxDrawdown: string;
  longestWins: number;
  longestLosses: number;
  averageSecondsWin: number | null;
  averageSecondsLoss: number | null;
  curve: number[];
  heatmap?: JournalHeatCell[];
  excursion?: JournalExcursion;
  groups: Record<GroupName, JournalGroup[]>;
}
export type JournalInsight = { good: boolean } & (
  | { code: "PAYOFF"; needed: number; winRate: number; averageWin: string; averageLoss: string }
  | { code: "HOLDS_LOSERS"; win: number; loss: number }
  | ({ code: "GROUP"; by: GroupName } & JournalGroup)
  | { code: "NO_STOP" | "SL_WIDENED" | "GAVE_BACK" | "QUICK_REENTRY"; trades: number; wins: number; net: string }
  | { code: "FEES"; fees: string; share: number }
);
export interface JournalDay {
  day: string;
  trades: number;
  wins: number;
  losses: number;
  net: string;
  note: string;
}
export interface Journal {
  currency: string;
  /** Trade tertua yang tersimpan untuk akun ini. */
  since: string | null;
  summary: JournalSummary;
  insights: JournalInsight[];
  days: JournalDay[];
  choices: { instruments: string[]; bots: { botId: string; botName: string }[]; tags: string[] };
  items: JournalTrade[];
  nextOffset: number | null;
  /** false bila Exness tidak menjawab, jadi trade terbaru mungkin belum masuk. */
  upToDate: boolean;
}
export interface JournalQuery {
  from?: string;
  to?: string;
  instrument?: string;
  bot?: string;
  result?: "win" | "loss";
  tag?: string;
}
