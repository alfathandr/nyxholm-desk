/** Isi jurnal menjadi kalimat biasa. Semua angka datang dari server, di sini hanya cara menuliskannya. */
import { botOf } from "@/components/ui/bot-id";
import type { BotId } from "@/components/ui/types";
import type {
  GroupName,
  JournalChange,
  JournalDetail,
  JournalFlag,
  JournalGroup,
  JournalInsight,
  JournalSummary,
  JournalTrade,
} from "@/lib/api/types/journal";
import { clock, duration, EMPTY, lot, money, percent, price, rMultiple, toNumber } from "@/lib/format";
import { digitsOf, ownerOf } from "./base";

const dateText = new Intl.DateTimeFormat("id-ID", { timeZone: "Asia/Jakarta", weekday: "long", day: "numeric", month: "long" });
const at = (iso: string) => `${dateText.format(new Date(iso))} ${clock(iso)} WIB`;

export const EXIT_TEXT: Record<JournalTrade["exitReason"], string> = {
  SL_HIT: "Kena Stop Loss",
  SL_PLUS_HIT: "Kena Stop Loss yang sudah mengunci untung",
  BE_HIT: "Kena Stop Loss di harga impas",
  TP_HIT: "Kena Take Profit",
  TP_PARTIAL: "Kena Take Profit sebagian",
  AI_CLOSE: "Ditutup AI",
  MANUAL_CLOSE: "Ditutup manual",
  BOT_CLOSE: "Ditutup bot",
  STOP_OUT: "Ditutup paksa broker (stop out)",
  KILL_SWITCH: "Ditutup kill switch",
  UNKNOWN: "Cara tutup tidak diketahui",
};
export const FLAG_TEXT: Record<JournalFlag, [text: string, tone: "good" | "bad" | "info"]> = {
  NO_STOP: ["Tidak pernah memakai Stop Loss", "bad"],
  SL_WIDENED: ["Stop Loss digeser menjauh atau dilepas", "bad"],
  GAVE_BACK: ["Sempat untung minimal 1R, lalu berakhir rugi", "bad"],
  BIG_LOSS: ["Rugi lebih besar daripada rencana Stop Loss awal", "bad"],
  FEES_ATE: ["Untung harga habis oleh komisi dan swap", "bad"],
  QUICK_REENTRY: ["Masuk lagi kurang dari 10 menit setelah rugi", "bad"],
  CUT_SHORT: ["Ditutup manual sebelum Stop Loss tersentuh", "info"],
  GOOD_R: ["Untung minimal 2 kali risiko awal", "good"],
};
const DAY = { mon: "Senin", tue: "Selasa", wed: "Rabu", thu: "Kamis", fri: "Jumat", sat: "Sabtu", sun: "Minggu" };
/* Jam sesi sama dengan pembagian di server: 00-08, 08-13, dan 13-22 UTC. */
const SESSION = { asia: "Asia", london: "London", ny: "New York", off_hours: "Di luar sesi utama" };
export const GROUPS: { value: GroupName; label: string }[] = [
  { value: "bot", label: "Pembuat" },
  { value: "instrument", label: "Instrumen" },
  { value: "side", label: "Arah" },
  { value: "session", label: "Sesi" },
  { value: "weekday", label: "Hari" },
  { value: "hour", label: "Jam" },
  { value: "exit", label: "Cara tutup" },
  { value: "tag", label: "Tag" },
];
export const maker = (t: { botId: string; botName?: string; origin?: string }): BotId => ownerOf({ ...t, botId: t.botId });
export function groupLabel(by: GroupName, key: string): string {
  if (by === "bot") return botOf(maker({ botId: key })).name;
  if (by === "side") return key === "buy" ? "Buy" : "Sell";
  if (by === "session") return SESSION[key as keyof typeof SESSION] ?? key;
  if (by === "weekday") return DAY[key as keyof typeof DAY] ?? key;
  if (by === "hour") return `${key}:00-${String(Number(key) + 3).padStart(2, "0")}:00 WIB`;
  if (by === "exit") return EXIT_TEXT[key as JournalTrade["exitReason"]] ?? key;
  return key;
}
const share = (v: number | null) => percent(v === null ? null : v * 100, false, 0);
export const winText = (g: Pick<JournalGroup, "trades" | "wins">) => `${g.trades} trade, ${g.wins} menang`;

export function headline(s: JournalSummary, currency: string): string {
  if (!s.trades) return "Belum ada trade yang ditutup di rentang ini.";
  const flat = s.trades - s.wins - s.losses;
  const parts = [`${s.wins} menang`, `${s.losses} kalah`, ...(flat ? [`${flat} impas`] : [])];
  return `${s.trades} trade: ${parts.join(", ")}. Rata-rata ${money(s.expectancy, currency, true)} per trade setelah biaya.`;
}
/** Angka utama beserta artinya, supaya terbaca tanpa kamus trading. */
export function facts(s: JournalSummary, currency: string): { label: string; value: string; means: string }[] {
  const cash = (v: string | null) => money(v, currency, true);
  return [
    { label: "Win rate", value: share(s.winRate), means: "Bagian trade yang berakhir untung." },
    {
      label: "Profit factor",
      value: s.profitFactor === null ? EMPTY : price(s.profitFactor, 2),
      means: "Total untung dibagi total rugi. Di atas 1 berarti untung lebih besar daripada rugi.",
    },
    { label: "Rata-rata untung", value: cash(s.averageWin), means: "Hasil rata-rata trade yang menang." },
    { label: "Rata-rata rugi", value: cash(s.averageLoss), means: "Hasil rata-rata trade yang kalah." },
    {
      label: "Rata-rata R",
      value: rMultiple(s.averageR),
      means: `1R adalah jarak dari entry ke Stop Loss pertama. +2R berarti untung dua kali risikonya. Dihitung dari ${s.tradesWithR} trade yang Stop Loss awalnya tercatat.`,
    },
    {
      label: "Penurunan terdalam",
      value: money(s.maxDrawdown, currency),
      means: "Turunnya hasil kumulatif dari titik tertinggi ke titik terendah sesudahnya.",
    },
    { label: "Terbesar", value: `${cash(s.largestWin)} / ${cash(s.largestLoss)}`, means: "Untung terbesar dan rugi terbesar dalam satu trade." },
    { label: "Beruntun", value: `${s.longestWins} menang / ${s.longestLosses} kalah`, means: "Deret menang dan kalah terpanjang." },
    {
      label: "Lama posisi",
      value: `${duration(s.averageSecondsWin)} / ${duration(s.averageSecondsLoss)}`,
      means: "Rata-rata lama trade untung dan trade rugi ditahan.",
    },
    {
      label: "Biaya",
      value: money((toNumber(s.commission) ?? 0) - (toNumber(s.swap) ?? 0), currency),
      means: "Komisi dan swap. Spread sudah termasuk di harga entry.",
    },
  ];
}

const HABIT: Record<"NO_STOP" | "SL_WIDENED" | "GAVE_BACK" | "QUICK_REENTRY", string> = {
  NO_STOP: "trade tanpa Stop Loss",
  SL_WIDENED: "trade yang Stop Loss-nya digeser menjauh atau dilepas",
  GAVE_BACK: "trade yang sempat untung minimal 1R lalu berakhir rugi",
  QUICK_REENTRY: "trade manual yang dibuka kurang dari 10 menit setelah rugi",
};
const BY: Record<GroupName, string> = {
  bot: "dari",
  instrument: "di",
  side: "di arah",
  session: "di sesi",
  weekday: "di hari",
  hour: "di jam",
  exit: "saat",
  tag: "di tag",
};
export function insightText(i: JournalInsight, currency: string): string {
  const cash = (v: string) => money(v, currency, true);
  switch (i.code) {
    case "PAYOFF":
      return `Rata-rata untung ${cash(i.averageWin)} dan rata-rata rugi ${cash(i.averageLoss)}. Dengan perbandingan ini win rate harus di atas ${share(i.needed)} supaya hasilnya untung. Sekarang ${share(i.winRate)}.`;
    case "HOLDS_LOSERS":
      return `Trade rugi ditahan rata-rata ${duration(i.loss)}, lebih lama daripada trade untung (${duration(i.win)}).`;
    case "GROUP":
      return `Hasil ${i.good ? "terbaik" : "terlemah"} ${BY[i.by]} ${groupLabel(i.by, i.key)}: ${cash(i.net)} dari ${winText(i)}.`;
    case "FEES":
      return `Komisi dan swap mengambil ${money(i.fees, currency)}, atau ${share(i.share)} dari untung kotor.`;
    default:
      return `${i.trades} ${HABIT[i.code]} menghasilkan ${cash(i.net)}, ${i.wins} di antaranya menang.`;
  }
}

const digits = (t: JournalTrade) => digitsOf({ specs: [] }, t.instrument, t.entryPrice ?? t.exitPrice);
export const level = (t: JournalTrade, v: string | null) => price(v, digits(t));
/** Cerita satu trade: masuk, perjalanan, lalu hasilnya. */
export function story(t: JournalTrade, currency: string): string[] {
  const side = t.side === "buy" ? "Buy" : "Sell";
  const open = `${side} ${lot(t.volume)} lot ${t.instrument} di ${level(t, t.entryPrice)}${t.openedAt ? `, ${at(t.openedAt)}` : ""}.`;
  const sl = t.firstStopLoss ? `Stop Loss awal ${level(t, t.firstStopLoss)}` : t.watched ? "Tanpa Stop Loss" : "Stop Loss awal tidak tercatat";
  const tp = t.firstTakeProfit ? `Take Profit awal ${level(t, t.firstTakeProfit)}` : t.watched ? "tanpa Take Profit" : "Take Profit awal tidak tercatat";
  const reach = [
    t.best && toNumber(t.best.money) ? `sempat untung ${money(t.best.money, currency, true)}${t.best.r === null ? "" : ` (${rMultiple(t.best.r)})`}` : null,
    t.worst && toNumber(t.worst.money)
      ? `sempat minus ${money(-Number(t.worst.money), currency)}${t.worst.r === null ? "" : ` (${rMultiple(-t.worst.r)})`}`
      : null,
  ].filter(Boolean);
  const held = t.durationSeconds === null ? "" : ` setelah ${duration(t.durationSeconds)}`;
  const steps = t.closes > 1 ? `, dalam ${t.closes} kali penutupan` : "";
  return [
    open,
    `${sl}, ${tp}.`,
    ...(reach.length ? [`Selama berjalan ${reach.join(" dan ")}.`] : []),
    `${EXIT_TEXT[t.exitReason]} di ${level(t, t.exitPrice)}${held}${steps}. Hasil bersih ${money(t.net, currency, true)}${t.r === null ? "" : `, atau ${rMultiple(t.r)}`}.`,
  ];
}
export function changeText(t: JournalDetail, c: JournalChange): string {
  if (c.field === "volume") return `Lot ${lot(c.from)} menjadi ${lot(c.to)}`;
  const name = c.field === "sl" ? "Stop Loss" : "Take Profit";
  if (!c.from) return `${name} dipasang di ${level(t, c.to)}`;
  return c.to ? `${name} ${level(t, c.from)} menjadi ${level(t, c.to)}` : `${name} ${level(t, c.from)} dilepas`;
}

/* Bulan ditulis "2026-12". Semua tanggal adalah hari WIB. */
export const today = (now = Date.now()) => new Date(now + 7 * 3_600_000).toISOString().slice(0, 10);
export function moveMonth(month: string, by: number): string {
  const [y, m] = month.split("-").map(Number) as [number, number];
  return new Date(Date.UTC(y, m - 1 + by, 1)).toISOString().slice(0, 7);
}
export function monthDays(month: string): string[] {
  const [y, m] = month.split("-").map(Number) as [number, number];
  const last = new Date(Date.UTC(y, m, 0)).getUTCDate();
  return Array.from({ length: last }, (_, i) => `${month}-${String(i + 1).padStart(2, "0")}`);
}
/** Kolom kosong sebelum tanggal 1, dengan Senin sebagai kolom pertama. */
export const lead = (month: string) => (new Date(`${month}-01T00:00:00Z`).getUTCDay() + 6) % 7;
const names = (o: Intl.DateTimeFormatOptions) => {
  const f = new Intl.DateTimeFormat("id-ID", { timeZone: "UTC", ...o });
  return (day: string) => f.format(new Date(`${day}T00:00:00Z`));
};
export const dayText = names({ weekday: "long", day: "numeric", month: "long", year: "numeric" });
const month = names({ month: "long", year: "numeric" });
export const monthText = (m: string) => month(`${m}-01`);
export const dayOf = (iso: string) => today(Date.parse(iso));
const brief = new Intl.NumberFormat("id-ID", { notation: "compact", maximumFractionDigits: 1 });
/** Angka pendek untuk kotak kalender. */
export function shortMoney(v: string): string {
  const n = Number(v);
  const size = Math.abs(n);
  return `${n > 0 ? "+" : n < 0 ? "-" : ""}${size < 100 ? price(size, size < 10 ? 1 : 0) : brief.format(size)}`;
}

const TEXT = /^[=+\-@\t\r]/;
/** Teks bebas yang diawali tanda rumus dijadikan teks biasa, supaya tidak dijalankan oleh Excel. */
const cell = (v: string | number | null, free = false): string => {
  const s = v === null ? "" : String(v);
  const safe = free && TEXT.test(s) ? `'${s}` : s;
  return /[",\n\r]/.test(safe) ? `"${safe.replaceAll('"', '""')}"` : safe;
};
export function toCsv(items: JournalTrade[], currency: string): string {
  const head = [
    "Posisi", "Dibuka", "Ditutup", "Instrumen", "Arah", "Lot", "Entry", "Exit", "Stop Loss awal", "Take Profit awal",
    "Hasil harga", "Komisi", "Swap", "Hasil bersih", "Mata uang", "R", "Untung tertinggi", "Rugi terdalam", "Lama (detik)",
    "Cara tutup", "Pembuat", "Alasan entry", "Tanda", "Nilai", "Tag", "Catatan",
  ]; // prettier-ignore
  const rows = items.map((t) => [
    ...[t.positionId, t.openedAt, t.closedAt, t.instrument, t.side === "buy" ? "Buy" : "Sell", t.volume, t.entryPrice, t.exitPrice].map((v) => cell(v)),
    ...[t.firstStopLoss, t.firstTakeProfit, t.gross, t.commission, t.swap, t.net, currency, t.r].map((v) => cell(v)),
    ...[t.best?.money ?? null, t.worst?.money ?? null, t.durationSeconds, EXIT_TEXT[t.exitReason]].map((v) => cell(v)),
    cell(t.botName, true),
    cell(t.entryReason, true),
    cell(t.flags.map((f) => FLAG_TEXT[f][0]).join("; ")),
    cell(t.rating),
    cell(t.tags.join("; "), true),
    cell(t.note, true),
  ]);
  /* BOM supaya Excel membaca huruf dengan benar. */
  return `\u{FEFF}${[head, ...rows].map((r) => r.join(",")).join("\r\n")}\r\n`;
}
