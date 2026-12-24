/** Kontrak AI Autopilot dan auditnya, disalin dari klien web Nyxholm. */
import type { TradingMode, TradingSide } from "./trading";

export interface TradingAutopilotConfig {
  enabled: boolean;
  intervalSeconds: number;
  activePositionIntervalSeconds: number;
  alignToCandleClose: boolean;
  fastProfitGuard?: boolean;
  autoExecutePlans?: boolean;
  armedPlanTtlMinutes?: number;
  allowOpenPosition: boolean;
  allowModifySltp: boolean;
  allowClosePosition: boolean;
  allowPendingOrders: boolean;
  strategyPrompt: string;
  scheduleEnabled?: boolean;
  scheduleStartTime?: string;
  scheduleEndTime?: string;
  scheduleDays?: number[];
  scheduleTimezone?: string;
}

export interface TradingAutopilotUpdateRequest {
  enabled?: boolean;
  intervalSeconds?: number;
  activePositionIntervalSeconds?: number;
  alignToCandleClose?: boolean;
  fastProfitGuard?: boolean;
  autoExecutePlans?: boolean;
  armedPlanTtlMinutes?: number;
  allowOpenPosition?: boolean;
  allowModifySltp?: boolean;
  allowClosePosition?: boolean;
  allowPendingOrders?: boolean;
  strategyPrompt?: string;
  scheduleEnabled?: boolean;
  scheduleStartTime?: string;
  scheduleEndTime?: string;
  scheduleDays?: number[];
  scheduleTimezone?: string;
  clearHalt?: boolean;
}

export type TradingAiPlanKind = "pullback_bounce" | "breakout" | "retest_breakout" | "sweep_reversal";

export type TradingAiPlanPriority = "primary" | "alternative";

export interface TradingChartFvg {
  side: "bullish" | "bearish";
  low: number;
  high: number;
  midpoint: number;
  formedAt: number;
  status: "fresh" | "mitigated_50";
}

export interface TradingChartLiquidityZone {
  kind: string;
  side: "bsl" | "ssl";
  price: number;
  zoneLow: number;
  zoneHigh: number;
  status: "untested" | "swept_rejected";
  label: string;
}

export interface TradingChartPatternMarker {
  time: number;
  price: number;
  kind: "tweezer_bottom" | "tweezer_top" | "bullish_sweep" | "bearish_sweep";
  side: TradingSide;
  label: string;
}

export interface TradingChartVolumeProfile {
  poc: number;
  vah: number;
  val: number;
  prevDayPoc?: number | null;
  prevDayVah?: number | null;
  prevDayVal?: number | null;
  prevDayPocNaked?: boolean;
  pricePosition: "above_vah" | "inside_va" | "below_val" | "at_poc";
  distanceFromPocUsd: number;
  valueAreaWidthUsd: number;
  pocVolumeSharePct: number;
  sourceDay: string;
}

export interface TradingChartStructures {
  fvgs: TradingChartFvg[];
  liquidityZones: TradingChartLiquidityZone[];
  patternMarkers: TradingChartPatternMarker[];
  volumeProfile?: TradingChartVolumeProfile | null;
}

export interface TradingAiPlanVisual {
  side: TradingSide;
  priority?: TradingAiPlanPriority;
  kind?: TradingAiPlanKind;
  zoneLow?: number;
  zoneHigh?: number;
  trigger?: number;
  sl?: number;
  tp?: number;
  invalidation?: number;
  strategyTag?: string;
  label?: string;
}

export interface TradingAutopilotLogItem {
  id: string;
  cycleNumber: number;
  mode: TradingMode;
  providerLabel: string;
  status: "idle" | "running" | "ok" | "error" | "skipped";
  priceBid?: string | null;
  priceAsk?: string | null;
  analysis: string;
  actions: Array<Record<string, unknown>>;
  receipts: string[];
  planVisuals?: TradingAiPlanVisual[];
  createdAt: string;
}

export type AutopilotPhase = "off" | "active" | "winding_down";

export type AutopilotWindDownReason = "user_off" | "daily_loss_limit" | "schedule_off";

export interface TradingAutopilotAIHealth {
  status: "ok" | "error" | "cooldown";
  engineType?: string | null;
  modelName?: string | null;
  errorCategory?: string | null;
  quotaResetAt?: string | null;
  retryAt?: string | null;
  checkedAt: string;
}

export interface TradingAutopilotState {
  config: TradingAutopilotConfig;
  phase: AutopilotPhase;
  windDownReason?: AutopilotWindDownReason | null;
  dailyLossUsd?: string;
  dailyLossLimitReached?: boolean;
  running: boolean;
  haltActive: boolean;
  activeGuardMode?: boolean;
  effectiveIntervalSeconds?: number;
  currentActivity?: string | null;
  cyclesCount: number;
  actionsExecutedCount: number;
  lastCycleAt?: string | null;
  nextCycleAt?: string | null;
  scheduleActiveNow?: boolean;
  schedulePausedUntilNextWindow?: boolean;
  nextScheduledStartAt?: string | null;
  nextScheduledStopAt?: string | null;
  lastStatus: "idle" | "running" | "ok" | "error" | "skipped";
  lastSummary?: string | null;
  lastError?: string | null;
  aiHealth?: TradingAutopilotAIHealth | null;
  recentLogs: TradingAutopilotLogItem[];
}

export type TradingHistorySection = "chat" | "ledger" | "performance";

export type TradingHistoryView = Partial<Record<TradingHistorySection, string>>;

export interface TradingJournalMistakeStat {
  tag: string;
  count: number;
  totalLossUsd: number;
  fixRecommendation: string;
}

export interface TradingJournalSummary {
  totalTrades: number;
  wins: number;
  losses: number;
  breakevens: number;
  winRatePct: number;
  netPnlUsd: number;
  grossProfitUsd: number;
  grossLossUsd: number;
  profitFactor: number | null;
  avgWinUsd: number;
  avgLossUsd: number;
  topMistakes: TradingJournalMistakeStat[];
  improvementActions: string[];
}

export interface TradingJournalEntry {
  id: string;
  mode: TradingMode;
  side: TradingSide;
  volume: string;
  entryPrice: string;
  exitPrice: string;
  pnlUsd: number;
  outcome: "win" | "loss" | "breakeven";
  entrySource: string;
  strategyTag?: string | null;
  planKind?: string | null;
  sessionName?: string | null;
  mistakeTags: string[];
  lesson?: string | null;
  closedAt: string;
}

export interface TradingAuditQueryParams {
  mode?: TradingMode | "";
  sessionId?: string;
  engineType?: string;
  modelName?: string;
  /** Asal posisi: all (default, tidak dikirim), ai (AI Autopilot), manual (sisanya). */
  origin?: "all" | "ai" | "manual";
  from?: string;
  to?: string;
  limit?: number;
}

export interface TradingAuditOverall {
  sessionsCount: number;
  cyclesCount: number;
  errorCount: number;
  errorRatePct: number;
  avgLatencyMs: number | null;
  totalTrades: number;
  wins: number;
  losses: number;
  breakevens: number;
  winRatePct: number;
  netPnlUsd: number;
  grossProfitUsd?: number;
  grossLossUsd?: number;
  profitFactor: number | null;
  avgWinUsd: number;
  avgLossUsd: number;
}

export interface TradingAuditEngineStats {
  engineType: string;
  sessions: number;
  cycles: number;
  errorCount: number;
  errorRatePct: number;
  avgLatencyMs: number | null;
  trades: number;
  wins: number;
  losses: number;
  breakevens?: number;
  winRatePct: number;
  netPnlUsd: number;
  profitFactor: number | null;
  avgWinUsd: number;
  avgLossUsd: number;
  topMistake: string | null;
}

export interface TradingAuditTokenUsage {
  calls: number;
  reportedCalls: number;
  inputTokens: number | null;
  outputTokens: number | null;
  totalTokens: number | null;
}

export interface TradingAuditModelStats extends TradingAuditEngineStats {
  modelName: string;
  tokenUsage?: TradingAuditTokenUsage | null;
}

export interface TradingAuditSession {
  tokenUsage?: TradingAuditTokenUsage | null;
  id: string;
  mode: TradingMode;
  engineType: string;
  modelName: string | null;
  providerLabel: string | null;
  startedAt: string;
  endedAt: string | null;
  endReason: string | null;
  status: string;
  durationSec: number | null;
  cyclesCount: number;
  actionsCount: number;
  errorCount: number;
  avgLatencyMs: number | null;
  tradesCount: number;
  wins: number;
  losses: number;
  netPnlUsd: number;
}

export interface TradingAuditCycle {
  id: string;
  cycleNumber: number;
  sessionId: string | null;
  mode: TradingMode;
  engineType: string | null;
  modelName: string | null;
  providerLabel: string;
  status: string;
  errorCategory?: string | null;
  quotaResetAt?: string | null;
  retryAt?: string | null;
  latencyMs: number | null;
  priceBid: string | null;
  priceAsk: string | null;
  analysis: string;
  actions: Array<Record<string, unknown>>;
  receipts: string[];
  planVisuals: TradingAiPlanVisual[];
  createdAt: string;
}

export interface TradingLifecycleEvent {
  id: number;
  kind: string;
  status: string;
  timestamp: string;
  orderId: string | null;
  positionId: string | null;
  reason: string | null;
  price: string | null;
  previousStopLoss: string | null;
  stopLoss: string | null;
}

export interface TradingLifecycleTrace {
  id: number;
  mode: TradingMode;
  entryType: string;
  cycleNumber: number | null;
  orderIds: string[];
  positionIds: string[];
  instrument: string | null;
  side: string | null;
  events: TradingLifecycleEvent[];
}

export interface TradingAuditReport {
  filters: {
    mode?: string | null;
    sessionId?: string | null;
    engineType?: string | null;
    modelName?: string | null;
    from?: string | null;
    to?: string | null;
    limit?: number;
    availableModels: string[];
    availableEngines: string[];
  };
  overall: TradingAuditOverall;
  byEngine: TradingAuditEngineStats[];
  byModel: TradingAuditModelStats[];
  sessions: TradingAuditSession[];
  trades: Array<
    TradingJournalEntry & {
      sessionId?: string | null;
      engineType?: string | null;
      modelName?: string | null;
      providerLabel?: string | null;
      rvol?: number | null;
      spreadUsd?: number | null;
      maxFavorableUsd?: number | null;
      durationSec?: number | null;
    }
  >;
  cycles: TradingAuditCycle[];
  tradeLifecycle?: TradingLifecycleTrace[];
}
