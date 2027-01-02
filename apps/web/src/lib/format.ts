/** Format angka Indonesia. Nilai kosong atau rusak selalu tampil "-", tidak pernah nol. */
export type Numeric = string | number | null | undefined;
export type Tone = "up" | "down" | "flat";
export const EMPTY = "-";

/** Nama pendek instrumen: aset yang diperdagangkan terhadap USD, jadi USDJPY menjadi "JPY". */
export const shortSymbol = (s: string): string => (s.startsWith("USD") ? s.slice(3, 6) : s.slice(0, 3));

export function toNumber(v: Numeric): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

const formats = new Map<string, Intl.NumberFormat>();
function format(n: number, min: number, max = min): string {
  const key = `${min}:${max}`;
  let f = formats.get(key);
  if (!f) formats.set(key, (f = new Intl.NumberFormat("id-ID", { minimumFractionDigits: min, maximumFractionDigits: max })));
  return f.format(n);
}

export const price = (v: Numeric, digits: number): string => {
  const n = toNumber(v);
  return n === null ? EMPTY : format(n, digits);
};
export const lot = (v: Numeric): string => {
  const n = toNumber(v);
  return n === null ? EMPTY : format(n, 2, 3);
};

const SYMBOL: Record<string, string> = { USD: "$", EUR: "€", GBP: "£" };
/** Uang dalam mata uang akun. Mata uang tanpa lambang ditulis di belakang, misalnya "1.250,00 USC". */
export function money(v: Numeric, currency: string, signed = false): string {
  const n = toNumber(v);
  if (n === null) return EMPTY;
  const text = format(Math.abs(n), 2);
  const zero = !/[1-9]/.test(text);
  const sign = zero ? "" : n < 0 ? "-" : signed ? "+" : "";
  const symbol = SYMBOL[currency.toUpperCase()];
  return symbol ? `${sign}${symbol}${text}` : `${sign}${text} ${currency}`.trimEnd();
}
export function percent(v: Numeric, signed = true, digits = 2): string {
  const n = toNumber(v);
  if (n === null) return EMPTY;
  const text = format(Math.abs(n), digits);
  return `${!/[1-9]/.test(text) ? "" : n < 0 ? "-" : signed ? "+" : ""}${text}%`;
}
export const rMultiple = (v: Numeric): string => {
  const n = toNumber(v);
  return n === null ? EMPTY : `${n < 0 ? "-" : "+"}${format(Math.abs(n), 2)}R`;
};
/** Arah nilai setelah dibulatkan dua desimal, supaya warna selalu cocok dengan angka yang tampil. */
export function tone(v: Numeric): Tone {
  const n = toNumber(v);
  return n === null || Math.abs(n) < 0.005 ? "flat" : n > 0 ? "up" : "down";
}

const WIB = "Asia/Jakarta";
const clockFmt = new Intl.DateTimeFormat("en-GB", { timeZone: WIB, hour: "2-digit", minute: "2-digit", second: "2-digit" });
type Instant = string | number | Date;
/** Jam WIB. Angka dibaca sebagai milidetik. */
export function clock(t: Instant | null | undefined, seconds = false): string {
  if (t === null || t === undefined || t === "") return EMPTY;
  const d = new Date(t);
  return Number.isNaN(d.getTime()) ? EMPTY : clockFmt.format(d).slice(0, seconds ? 8 : 5);
}
const dateFmt = new Intl.DateTimeFormat("id-ID", {
  timeZone: WIB,
  weekday: "long",
  day: "numeric",
  month: "long",
  year: "numeric",
});
/** Hari dan tanggal WIB: "Hari ini, Jumat 25 Desember 2026". */
export function dayName(t: number, now: number): string {
  if (Number.isNaN(t)) return "Tanggal tidak diketahui";
  const f = (x: number) => dateFmt.format(x).replace(",", "");
  const near = f(t) === f(now) ? "Hari ini, " : f(t) === f(now - 86_400_000) ? "Kemarin, " : "";
  return near + f(t);
}
export function duration(seconds: Numeric): string {
  const s = toNumber(seconds);
  if (s === null || s < 0) return EMPTY;
  const m = Math.floor(s / 60);
  if (m < 1) return `${Math.floor(s)} dtk`;
  if (m < 60) return `${m} mnt`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h} jam ${m % 60} mnt` : `${h} jam`;
  return h % 24 ? `${Math.floor(h / 24)} hari ${h % 24} jam` : `${Math.floor(h / 24)} hari`;
}
export const memory = (bytes: number): string => (bytes < 1024 ** 3 ? `${price(bytes / 1024 ** 2, 0)} MB` : `${price(bytes / 1024 ** 3, 1)} GB`);
/** Awal hari trading berjalan: 00:00 WIB. */
export function tradingDayStart(now = Date.now()): number {
  const day = 86_400_000;
  const offset = 7 * 3_600_000;
  return Math.floor((now + offset) / day) * day - offset;
}
