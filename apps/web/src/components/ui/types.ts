import type { ReactNode } from "react";

declare module "react" {
  interface CSSProperties {
    /** Warna identitas bot, dibaca oleh ui.css. */
    "--bot"?: string;
  }
}

export type Tone = "up" | "down" | "flat";
/** `unknown`: backend tidak menyebut pembuatnya. */
export type CustomBotId = `custom_${string}`;
/** `custom`: semua bot impor sebagai satu kelompok, untuk filter dan legenda. */
export type BotId = "ai_autopilot" | "mm_hunter" | "trend_runner" | "custom" | CustomBotId | "python_bot" | "manual" | "unknown";
/** Jenis akun Exness yang dipakai. `live` tampil sebagai "Real". */
export type Mode = "live" | "demo";
export type Symbol4 = "XAUUSD" | "BTCUSD" | "ETHUSD" | "EURUSD" | "XAGUSD" | "GBPUSD" | "USDJPY";
export type BotStatus = "OFF" | "SCANNING" | "IN_POSITION" | "COOLDOWN" | "PAUSED" | "DAY_HALTED" | "ERROR";
export interface IconProps {
  name: string;
  size?: number;
  label?: string;
}
export interface ButtonProps {
  className?: string;
  variant?: "primary" | "neutral" | "ghost" | "buy" | "sell" | "sell-soft" | "danger";
  size?: "s" | "m" | "l";
  icon?: string;
  block?: boolean;
  loading?: boolean;
  disabled?: boolean;
  onClick?: () => void;
  type?: "button" | "submit";
  "aria-label"?: string;
  children: ReactNode;
}
export interface IconButtonProps {
  icon: string;
  label: string;
  variant?: "solid" | "ghost" | "hero";
  active?: boolean;
  badge?: number;
  disabled?: boolean;
  onClick?: () => void;
}
export interface SegmentedProps<T extends string = string> {
  options: { value: T; label: string; icon?: string; count?: number }[];
  value: T;
  onChange?: (v: T) => void;
  label: string;
  variant?: "pill" | "quiet";
  size?: "s" | "m";
  disabled?: boolean;
}
export interface SwitchProps {
  checked: boolean;
  onChange?: (v: boolean) => void;
  label: string;
  hint?: string;
  hideLabel?: boolean;
  disabled?: boolean;
}
export interface StepperProps {
  label: string;
  value: number;
  onChange?: (v: number) => void;
  min?: number;
  max?: number;
  step?: number;
  digits?: number;
  unit?: string;
  hint?: string;
  disabled?: boolean;
}
export interface BotBadgeProps {
  bot: BotId;
  compact?: boolean;
}
export interface StatusPillProps {
  status: BotStatus;
  detail?: string;
}
export interface ModeTagProps {
  mode: Mode;
}
export interface DeltaProps {
  value: string;
  tone: Tone;
  size?: "sm" | "md" | "lg" | "xl";
  icon?: boolean;
}
export interface InstrumentMarkProps {
  symbol: Symbol4;
  size?: number;
}
export interface SparklineProps {
  data: number[];
  tone?: Tone;
  width?: number;
  height?: number;
}
export interface NavBarProps {
  value: string;
  onChange?: (v: string) => void;
  layout?: "bar" | "rail";
  alerts?: string[];
  items?: { value: string; label: string; icon: string }[];
}
export interface ProfileSwitcherProps {
  /** `mode` kosong bila server belum menjawab. */
  profiles: { id: string; name: string; detail: string; mode?: Mode; connection?: "ok" | "failed" | "unknown" }[];
  value: string;
  onChange?: (id: string) => void;
  onManage?: () => void;
  /** Tujuan lain di bawah daftar profile. */
  links?: { icon: string; label: string; onClick: () => void }[];
  onInstall?: () => void;
  onLogout?: () => void;
  locked?: boolean;
  onHero?: boolean;
  defaultOpen?: boolean;
}
export interface BalanceHeroProps {
  label?: string;
  balance: string;
  cents?: string;
  sub?: string;
  pnl: string;
  pnlLabel?: string;
  floating: string;
  running: number | null;
  /** Angka diganti kerangka selama akun pertama kali dimuat. */
  loading?: boolean;
  curve?: number[];
  header?: ReactNode;
  defaultHidden?: boolean;
}
export interface KpiTileProps {
  label: string;
  value: string;
  tone?: Tone;
  sub?: string;
  icon?: string;
}
export interface InstrumentRowProps {
  symbol: Symbol4;
  name: string;
  price: string;
  change: string;
  tone: Tone;
  spread?: string;
  spark?: number[];
  bots?: BotId[];
  selected?: boolean;
  closed?: boolean;
  loading?: boolean;
  onClick?: () => void;
}
export interface PerformanceCardProps {
  curve: number[];
  total: string;
  tone: Tone;
  stats: { label: string; value: string; tone?: Tone }[];
  range?: string;
  ranges?: string[];
  onRange?: (r: string) => void;
}
export interface BotCardProps {
  bot: BotId;
  mode?: Mode;
  status: BotStatus;
  statusDetail?: string;
  enabled: boolean;
  onToggle?: (v: boolean) => void;
  pnl: string;
  tone?: Tone;
  open: number;
  trades: number;
  winRate: string;
  instruments?: Symbol4[];
  aiGuard?: boolean;
  warning?: string;
  /** Saklar dan jeda tidak bisa dipakai. */
  locked?: boolean;
  onSettings?: () => void;
  onPause?: () => void;
  onAudit?: () => void;
}
export interface BotTileProps {
  bot: BotId;
  mode?: Mode;
  instruments?: Symbol4[];
  aiGuard?: boolean;
  note?: string;
  status: BotStatus;
  statusDetail?: string;
  enabled: boolean;
  onToggle?: (v: boolean) => void;
  locked?: boolean;
  pnl: string;
  tone?: Tone;
  onOpen?: () => void;
}
export interface InstrumentChipsProps {
  value: Symbol4[];
  onChange?: (v: Symbol4[]) => void;
  options?: Symbol4[];
  label?: string;
}
export type AiSettings = { enabled: boolean; scanInterval: number; guardInterval: number };
export type PythonBotSettings = { enabled: boolean; instruments: Symbol4[]; aiGuard?: boolean };
export interface BotSettingsProps {
  bot: BotId;
  value: AiSettings | PythonBotSettings;
  /** Instrumen yang bisa dinyalakan. Tanpa ini, empat instrumen desain. */
  choices?: Symbol4[];
  onChange?: (v: AiSettings | PythonBotSettings, changed: string) => void;
  onSave?: () => void;
  saving?: boolean;
  dirty?: boolean;
  status?: BotStatus;
  statusDetail?: string;
  open?: number;
  today?: { label: string; value: string; tone?: Tone }[];
  month?: { label: string; value: string; tone?: Tone }[];
  monthSince?: string;
  warning?: string;
  /** Alasan semua saklar terkunci. */
  locked?: string;
  /** Satu perubahan sedang dikirim. */
  busy?: boolean;
  onPause?: () => void;
  onAudit?: () => void;
  onRisk?: () => void;
  onSchedule?: () => void;
  onNews?: () => void;
  onReplay?: () => void;
  /** Jadwal yang berlaku. Kosong: tanpa jadwal. */
  schedule?: string;
  /** Aturan bot impor. */
  onRules?: () => void;
  onClose?: () => void;
}
export interface ConfirmSheetProps {
  title: string;
  body: string;
  facts?: { label: string; value: string }[];
  acknowledge?: string;
  confirmLabel: string;
  cancelLabel?: string;
  danger?: boolean;
  busy?: boolean;
  /** Alasan tombol konfirmasi terkunci, misalnya sedang offline. */
  blocked?: string;
  /** Pilihan tambahan di atas tombol. */
  children?: ReactNode;
  onConfirm?: () => void;
  onCancel?: () => void;
}
export interface RiskGuardProps {
  items: { label: string; used: string; limit: string; pct: number }[];
  killActive?: boolean;
  locked?: boolean;
  note?: string;
  onKill?: () => void;
  onEdit?: () => void;
}
export interface Candle {
  /** Awal candle, detik Unix. */
  t?: number;
  o: number;
  h: number;
  l: number;
  c: number;
  v?: number;
}
export interface OrderPlanLevel {
  kind: "be" | "sl_plus" | "trail" | "runner" | "partial";
  price: number;
  label?: string;
  locks?: string;
  money?: string;
  done?: boolean;
  estimated?: boolean;
}
export interface ChartOrder {
  id: string;
  bot: BotId;
  side: "buy" | "sell";
  lot: string;
  mode?: Mode;
  entry: number;
  at: number;
  pnl: string;
  tone: Tone;
  r?: string;
  sl?: number;
  slKind?: "sl" | "sl_be" | "sl_plus";
  slMoney?: string;
  tp?: number;
  tpMoney?: string;
  plan?: OrderPlanLevel[];
}
export interface ChartMarker {
  at: number;
  side: "buy" | "sell";
  bot: BotId;
  kind?: "entry" | "exit";
  pnl?: string;
  orderId?: string;
}
export interface ChartLevel {
  kind: "poc" | "vah" | "val" | "ppoc" | "liquidity" | "session" | "pivot" | "sr";
  label: string;
  price: number;
  swept?: boolean;
}
/** Skala chart untuk lapisan tambahan. `at` dan `price` adalah kebalikan `x` dan `y`. */
export interface ChartGeometry {
  x: (index: number) => number;
  y: (price: number) => number;
  at: (x: number) => number;
  price: (y: number) => number;
  /** Pola candle yang tampil dan letak tandanya. */
  patterns?: { q: ChartPattern; x: number; y: number }[];
  /** Lebar sampai sumbu harga, lebar area candle, tinggi, dan batas atas di bawah legenda. */
  width: number;
  plot: number;
  height: number;
  top: number;
  /** Rencana satu order sedang dibuka. */
  focused?: boolean;
}
export type PatternGrade = "A+" | "A" | "B" | "C";
export interface PatternFactor {
  id: string;
  label: string;
  detail: string;
  status: "pass" | "warn" | "fail";
}
export interface ChartPattern {
  at: number;
  side: "buy" | "sell";
  /** Huruf pertamanya menjadi tanda di chart. */
  label: string;
  /** Hasil candle konfirmasi. Tanpa ini hanya hurufnya yang tampil. */
  state?: "wait" | "ok" | "fail";
  /** Setup-nya sudah selesai: tandanya redup dan namanya tidak ditulis lagi. */
  done?: boolean;
  /** Tulisan setelah terkonfirmasi, misalnya "Sweep Buy". */
  text?: string;
  grade?: PatternGrade;
  score?: number;
  factors?: PatternFactor[];
  hardFail?: string | null;
}
export interface PriceChartProps {
  candles: Candle[];
  height?: number;
  digits?: number;
  /** Harga Ask saat ini. Candle memakai Bid, jadi jarak keduanya adalah spread. */
  ask?: number;
  bars?: number;
  style?: "candles" | "hollow" | "bars" | "line" | "area";
  series?: "candles" | "hollow" | "bars" | "line" | "area";
  legend?: { symbol: string; timeframe: string; spread?: string; trend?: { label: string; tone: Tone } };
  controls?: boolean;
  footer?: ReactNode;
  wheelZoom?: boolean;
  /** Teks dan sumbu harga lebih kecil, untuk ponsel. */
  dense?: boolean;
  orders?: ChartOrder[];
  focus?: string | null;
  onFocus?: (id: string | null) => void;
  markers?: ChartMarker[];
  emas?: { speed: "fast" | "mid" | "slow"; data: (number | null)[] }[];
  lines?: { kind: "entry" | "sl" | "tp" | "ai" | "pending" | "level"; price: number; label?: string }[];
  zones?: { from: number; top: number; bottom: number; label: string }[];
  vpvr?: boolean;
  levels?: ChartLevel[];
  patterns?: ChartPattern[];
  walls?: { side: "buy" | "sell"; price: number; size: number; label: string }[];
  events?: { at: number; label: string }[];
  smas?: (number | null)[][];
  vwap?: (number | null)[];
  bands?: { upper: (number | null)[]; mid: (number | null)[]; lower: (number | null)[] };
  macd?: { line: (number | null)[]; signal: (number | null)[]; hist: (number | null)[] };
  rsi?: (number | null)[];
  volume?: boolean;
  times?: string[];
  /** Harga yang harus ikut terlihat, di luar candle dan garis. */
  fit?: number[];
  /** Order yang TP dan SL utamanya digambar oleh `overlay`. */
  handles?: ReadonlySet<string>;
  /** Label harga tambahan di sumbu kanan. Tidak ikut menentukan skala. */
  axis?: { price: number; v: string }[];
  /** Digambar di atas chart, misalnya alat gambar. */
  overlay?: (g: ChartGeometry) => ReactNode;
}
export interface OrderLevelsProps {
  order: ChartOrder;
  digits?: number;
}
export interface ChartBotFilterProps {
  value?: BotId[];
  onChange?: (v: BotId[]) => void;
  counts?: Partial<Record<BotId, number>>;
  history?: boolean;
  onHistory?: (v: boolean) => void;
  compact?: boolean;
  /** Pembuat yang tidak pernah ada di akun ini. */
  hide?: BotId[];
}
export interface ChartToolbarProps {
  timeframe: "M1" | "M5" | "M15" | "H1" | "H4";
  onTimeframe?: (t: string) => void;
  active?: string[];
  onTool?: (k: string) => void;
  indicatorCount?: number;
  readOnly?: boolean;
  aiPanel?: boolean;
  /** Tombol rekomendasi entry di samping rencana AI. */
  hint?: boolean;
  /** Tombol "Alarm harga". Tamu tidak punya alarm. */
  alarm?: boolean;
  /** Tombol yang tidak ditampilkan. */
  hide?: string[];
}
export interface DrawingToolsProps {
  /** Volume profile pada rentang pilihan. */
  profile?: boolean;
  tool?: string;
  onTool?: (k: string) => void;
  magnet?: boolean;
  onMagnet?: () => void;
  onUndo?: () => void;
  onRedo?: () => void;
  onClear?: () => void;
  layout?: "horizontal" | "vertical";
}
export interface IndicatorListProps {
  items: { id: string | number; group: string; name: string; detail?: string; on: boolean }[];
  onToggle?: (id: string | number) => void;
  onEdit?: (id: string | number) => void;
}
export interface EventRowProps {
  time: string;
  title: string;
  /** Pengganti mata uang, perkiraan, dan nilai sebelumnya bila sumber tidak mengirimnya. */
  detail?: string;
  currency?: string;
  impact?: "Tinggi" | "Sedang" | "Rendah";
  forecast?: string;
  previous?: string;
  eta?: string;
}
export interface QuickOrderProps {
  bid: string;
  ask: string;
  spread: string;
  lot: number;
  /** Lot terkecil, terbesar, dan kelipatannya dari spesifikasi broker. */
  minLot?: number;
  maxLot?: number;
  lotStep?: number;
  onLot?: (v: number) => void;
  onBuy?: () => void;
  onSell?: () => void;
  disabled?: boolean;
  note?: string;
  /** Peringatan kondisi pasar (misal HMR aktif atau spread melebar) tepat di dekat tombol order. */
  warn?: ReactNode;
  /** Sorot label spread saat sedang melebar jauh di atas normal. */
  spreadWarn?: boolean;
  /** Baris preset ukuran lot cepat di bawah stepper lot. */
  presets?: ReactNode;
  /** Menggantikan catatan, misalnya untuk mengaktifkan instrumen yang sedang dilihat. */
  action?: ReactNode;
}
export interface OrderTicketProps {
  symbol: Symbol4;
  profile: string;
  mode?: Mode;
  side: "buy" | "sell";
  onSide?: (s: "buy" | "sell") => void;
  type?: "market" | "limit" | "stop";
  onType?: (t: string) => void;
  price?: number;
  onPrice?: (v: number) => void;
  lot: number;
  minLot?: number;
  maxLot?: number;
  lotStep?: number;
  onLot?: (v: number) => void;
  /** Null berarti order dikirim tanpa level itu. */
  sl: number | null;
  /** NaN berarti dipasang di jarak bawaan. */
  onSl?: (v: number | null) => void;
  tp: number | null;
  onTp?: (v: number | null) => void;
  digits?: number;
  risk: string;
  target: string;
  rr: string;
  /** Perkiraan margin terpakai bila spesifikasi dan leverage tersedia. */
  margin?: string;
  blockedReason?: string;
  action?: ReactNode;
  busy?: boolean;
  /** Di bawah judul, misalnya tautan ke syarat instrumen. */
  info?: ReactNode;
  /** Pilihan menghitung lot dari risiko, di bawah kolom lot. */
  sizing?: ReactNode;
  /** Lot dihitung sendiri, jadi kolomnya terkunci. */
  sized?: boolean;
  /** Pilihan memakai Stop Loss dan Take Profit atau tidak, di atas kedua kolomnya. */
  levels?: ReactNode;
  onSubmit?: () => void;
}
export interface PositionCardProps {
  symbol: Symbol4;
  bot: BotId;
  mode?: Mode;
  side: "buy" | "sell";
  lot: string;
  entry: string;
  current: string;
  sl: string;
  slLabel?: string;
  /** Trailing Stop yang sedang berjalan, misalnya "Trailing 5,00". */
  trailing?: string;
  /** Ambil profit parsial (TP1) yang sedang aktif di server. */
  scaleOut?: string;
  tp: string;
  pnl: string;
  tone: Tone;
  r: string;
  age: string;
  /** Tidak diisi bila SL atau TP kosong, dan bilahnya tidak digambar. */
  progress?: number;
  entryAt?: number;
  aiGuard?: boolean;
  readOnly?: boolean;
  locked?: boolean;
  /** Hanya "SL ke entry" yang terkunci, misalnya saat harga basi. */
  slLocked?: boolean;
  onEdit?: () => void;
  onBreakeven?: () => void;
  onClose?: () => void;
  onShare?: () => void;
}
export interface PositionTableProps {
  rows: {
    id: string | number;
    symbol: Symbol4;
    side: "buy" | "sell";
    bot: BotId;
    mode?: Mode;
    lot: string;
    entry: string;
    current: string;
    sl: string;
    tp: string;
    r: string;
    pnl: string;
    tone: Tone;
  }[];
  onEdit?: (id: string | number) => void;
  onClose?: (id: string | number) => void;
  onShare?: (id: string | number) => void;
  onSelect?: (id: string | number) => void;
  selected?: string | number | null;
  readOnly?: boolean;
  /** Aksi terkunci untuk semua baris, atau hanya baris yang sedang diproses. */
  locked?: boolean | ((id: string | number) => boolean);
}
export interface TradeRowProps {
  symbol: Symbol4;
  bot: BotId;
  side: "buy" | "sell" | null;
  lot: string;
  open: string;
  close: string;
  exit: "SL" | "SL_PLUS" | "BE" | "TP" | "AI" | "BOT" | "MANUAL" | "SYSTEM" | "UNKNOWN";
  pnl: string;
  tone: Tone;
  time: string;
  onShare?: () => void;
}
export interface OrderBookProps {
  asks: { price: string; size: string; total: number; wall?: boolean }[];
  bids: { price: string; size: string; total: number; wall?: boolean }[];
  spread: string;
  buyPressure: number;
  note?: string;
}
export interface AiHudProps {
  state: "analyzing" | "guard" | "monitoring" | "scheduled" | "standby";
  countdown?: string;
  cycle?: number;
  bias?: string;
  biasTone?: Tone;
  confidence?: string;
  summary?: string;
  enabled: boolean;
  locked?: boolean;
  onToggle?: (v: boolean) => void;
  onScan?: () => void;
}
export interface AiPlanCardProps {
  cycle: number;
  validFor?: string;
  /** Jam rencana dibuat, dipakai bila masa berlakunya tidak diketahui. */
  madeAt?: string;
  plans: {
    side: "buy" | "sell";
    kind: string;
    priority: string;
    status?: string;
    hot?: boolean;
    entry: string;
    sl: string;
    tp: string;
    rr: string;
  }[];
}
export interface DecisionLogItemProps {
  bot?: BotId;
  symbol?: Symbol4;
  time: string;
  cycle?: number;
  decision: "executed" | "hold" | "skipped" | "error" | "guard";
  lines?: { label: string; text: string }[];
  actions?: string[];
  defaultOpen?: boolean;
}
export interface ChatMessageProps {
  role: "user" | "assistant";
  time: string;
  model?: string;
  streaming?: boolean;
  images?: string[];
  markdown?: boolean;
  children: ReactNode;
}
export interface ChatComposerProps {
  value?: string;
  onChange?: (v: string) => void;
  onSend?: (v: string, images?: string[]) => void;
  onStop?: () => void;
  prompts?: string[];
  commands?: { cmd: string; desc: string; takesArgs?: boolean }[];
  streaming?: boolean;
  disabled?: boolean;
  /** Tombol lampiran gambar. Mati secara bawaan, sama seperti di desain. */
  allowImages?: boolean;
  placeholder?: string;
}

export interface SharePortfolioData {
  title: string;
  period: string;
  date: string;
  mode: Mode;
  pct: string;
  /** Dasar persennya, bila bukan ekuitas awal periode. */
  note?: string;
  pnl: string;
  balance: string;
  tone: Tone;
  curve: number[];
  stats: { label: string; value: string }[];
  bots: { bot: BotId; pct: string; pnl: string; tone: Tone }[];
}
export interface ShareOrderData {
  symbol: Symbol4;
  side: "buy" | "sell";
  bot: BotId;
  mode: Mode;
  status: string;
  date: string;
  duration: string;
  lot: string;
  r: string;
  pct: string;
  pnl: string;
  tone: Tone;
  entry: string;
  price: string;
  priceLabel: string;
  sl: string;
  tp: string;
  rr: string;
  line: number[];
  entryAt: number;
}
export interface ShareCardProps {
  kind?: "portfolio" | "order";
  data: SharePortfolioData | ShareOrderData;
  format?: "post" | "story";
  showMoney?: boolean;
  showLevels?: boolean;
  onImage?: (image: { url: string; blob: Blob | null }) => void;
}
export interface ShareSheetProps {
  kind?: "portfolio" | "order";
  periods?: { value: string; label: string; data: SharePortfolioData }[];
  data?: ShareOrderData;
  defaultFormat?: "post" | "story";
  onClose?: () => void;
  onNotice?: (text: string) => void;
}
export interface InstrumentTabsProps {
  items: { symbol: Symbol4; price: string; change: string; tone: Tone; loading?: boolean }[];
  value?: Symbol4;
  onChange?: (symbol: Symbol4) => void;
  href?: string;
}
export type BotRowProps = BotTileProps;
export interface WordmarkProps {
  width?: number;
}
export interface AiLiveState {
  state: "analyzing" | "guard" | "monitoring" | "scheduled" | "standby";
  symbol: Symbol4;
  note: string;
  task?: string;
  countdown?: string | null;
  progress?: number;
}
export type AiFeedDecision = Extract<AiFeedItem, { type: "decision" }>;
export type AiFeedItem =
  | {
      id: string | number;
      type: "message";
      role: "user" | "assistant";
      time: string;
      text: string;
      model?: string;
      streaming?: boolean;
      images?: string[];
      markdown?: boolean;
    }
  | {
      id: string | number;
      type: "decision";
      bot: BotId;
      symbol?: Symbol4;
      time: string;
      cycle?: number;
      guard?: boolean;
      price?: string;
      decision: "executed" | "hold" | "skipped" | "error" | "guard";
      lines: { label: string; text: string }[];
      actions?: string[];
      fresh?: boolean;
    };
export interface AiFeedProps {
  items: AiFeedItem[];
  live?: AiLiveState;
  order?: "newest-last" | "newest-first";
  enabled?: boolean;
  onToggle?: (v: boolean) => void;
  onScan?: () => void;
  onSend?: (text: string, images?: string[]) => void;
  onStop?: () => void;
  busy?: boolean;
  /** Saklar AI, scan, dan chat tidak bisa dipakai. */
  locked?: boolean;
  /** Saklar AI sedang diproses server. Chat tetap bisa dipakai. */
  switching?: boolean;
  allowImages?: boolean;
  prompts?: string[];
  commands?: { cmd: string; desc: string; takesArgs?: boolean }[];
  header?: boolean;
  filters?: boolean;
  /** Tanpa kolom chat. */
  readOnly?: boolean;
  defaultFilter?: "all" | "decision" | "message";
  placeholder?: string;
}
export interface AiDrawerProps {
  live: AiLiveState;
  summary: string;
  children: ReactNode;
  defaultSnap?: 0 | 1 | 2;
}
export interface MarketCardProps {
  symbol: Symbol4;
  name: string;
  price: string;
  change: string;
  tone: Tone;
  spark: number[];
  status: string;
  statusTone?: "idle" | "info" | "up";
  note?: string;
  href?: string;
  onClick?: () => void;
}
