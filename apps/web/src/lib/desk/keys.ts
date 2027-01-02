import type { Symbol4 } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";

const live = ["live"] as const;
/** Semua kunci cache. Yang berawalan `live` dimuat ulang setiap kali sambungan harga pulih. */
export const keys = {
  live,
  status: [...live, "status"] as const,
  account: [...live, "account"] as const,
  positions: [...live, "positions"] as const,
  orders: [...live, "orders"] as const,
  autopilot: [...live, "autopilot"] as const,
  bots: [...live, "bots"] as const,
  history: [...live, "history"] as const,
  pastOrders: [...live, "past-orders"] as const,
  exnessAccount: [...live, "exness-account"] as const,
  conditions: (s: Symbol4) => ["conditions", s] as const,
  activity: (s: Symbol4) => [...live, "activity", s] as const,
  candles: (s: Symbol4, tf: TradingTimeframe) => ["candles", s, tf] as const,
  watch: (s: Symbol4, tf: TradingTimeframe) => ["watch", s, tf] as const,
  /** Bar untuk gambar berbagi. */
  line: (s: Symbol4, tf: TradingTimeframe) => ["line", s, tf] as const,
  trade: (position: string) => ["trade", position] as const,
  book: (s: Symbol4) => ["book", s] as const,
  botConfig: (bot: string) => [...live, "bot-config", bot] as const,
  customBots: [...live, "custom-bots"] as const,
  botGuide: ["bot-guide"] as const,
  alarms: [...live, "alarms"] as const,
  replay: (bot: string) => ["replay", bot] as const,
  signalReport: ["signal-report"] as const,
  limits: [...live, "limits"] as const,
  journal: [...live, "journal"] as const,
  specs: ["specs"] as const,
  exposure: ["exposure"] as const,
  accounts: ["accounts"] as const,
  events: ["events"] as const,
  /** Nomor revisi setelan ikut di kunci, jadi setelan bot yang diubah langsung dihitung ulang. */
  signal: (s: Symbol4, revision: number | null) => ["sinyal", s, revision] as const,
  audit: (bot: string) => ["audit", bot] as const,
};
