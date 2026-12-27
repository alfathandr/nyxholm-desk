/** Potongan kecil yang dipakai semua adaptor: instrumen, pembuat, teks AI, dan uang. */
import { groupOf, isCustom, nameBot } from "@/components/ui/bot-id";
import type { BotId, Mode, Symbol4 } from "@/components/ui/types";
import type { InstrumentSpec } from "@/lib/api/types/market";
import type { ExnessAccount, ExnessEnvAccount } from "@/lib/api/types/accounts";
import type { TradingAccount, TradingQuote } from "@/lib/api/types/trading";
import { EMPTY, money, price, shortSymbol, toNumber, type Numeric } from "@/lib/format";
import { contractSize, marginFor, moneyAt } from "@/lib/pnl";

export const SYMBOLS: Symbol4[] = ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD", "XAGUSD", "GBPUSD", "USDJPY"];
/** Pilihan instrumen dengan nama pendek, supaya ketujuhnya muat di ponsel. */
export const SYMBOL_OPTIONS = SYMBOLS.map((s) => ({ value: s, label: shortSymbol(s) }));
export const SYMBOL_NAME: Record<Symbol4, string> = {
  XAUUSD: "Emas",
  BTCUSD: "Bitcoin",
  ETHUSD: "Ethereum",
  EURUSD: "Euro",
  XAGUSD: "Perak",
  GBPUSD: "Pound",
  USDJPY: "Yen Jepang",
};
/** Jarak SL bawaan dalam harga, sama dengan desain. TP bawaan dua kalinya. */
export const STOP: Record<Symbol4, number> = {
  XAUUSD: 8,
  BTCUSD: 160,
  ETHUSD: 8.8,
  EURUSD: 0.00048,
  XAGUSD: 0.32,
  GBPUSD: 0.0006,
  USDJPY: 0.07,
};
export const isCrypto = (s: Symbol4) => s === "BTCUSD" || s === "ETHUSD";
/** Engine bisa mengirim akhiran broker, misalnya "XAUUSDm". */
export function symbolOf(s: string | null | undefined): Symbol4 | null {
  const t = (s ?? "").toUpperCase().replace(/[^A-Z]/g, "");
  return SYMBOLS.find((x) => t.startsWith(x)) ?? null;
}

export const BOT_ORDER: BotId[] = ["ai_autopilot", "mm_hunter", "trend_runner", "custom", "manual"];
/** Pembuat yang tidak punya tombol filter, misalnya yang tidak diketahui, selalu tampil. */
export const seenIn = (b: BotId, picked: BotId[]) => !BOT_ORDER.includes(groupOf(b)) || picked.includes(groupOf(b));
interface Owned {
  botId?: string | null;
  botName?: string | null;
  origin?: string | null;
  positionOrigin?: string | null;
}
/** Pembuat posisi: `botId` dari engine, lalu asal posisi. `unknown` bila keduanya tidak dikirim. */
export function ownerOf(p: Owned): BotId {
  const id = p.botId as BotId | null | undefined;
  if (id && isCustom(id)) nameBot(id, p.botName);
  if (id && (BOT_ORDER.includes(id) || id === "python_bot" || isCustom(id))) return id;
  if (id) return "unknown";
  /* Pada riwayat, `origin` berarti siapa yang menutup. Asal posisinya ada di `positionOrigin`. */
  const from = "positionOrigin" in p ? p.positionOrigin : p.origin;
  return from === "AI_AUTOPILOT" ? "ai_autopilot" : from === "PYTHON_BOT" ? "python_bot" : from ? "manual" : "unknown";
}

interface AccountList {
  accounts: ExnessAccount[];
  envAccount: ExnessEnvAccount | null;
}
/** Akun Exness jenis demo tidak memakai uang sungguhan. Jenis yang belum diketahui dianggap real. */
export const isDemo = (a: AccountList | undefined): boolean =>
  (a?.accounts.find((x) => x.isActive) ?? a?.envAccount)?.mode === "demo";

export interface Desk {
  specs: InstrumentSpec[];
  account: TradingAccount | undefined;
  /** Akun yang sedang dipakai berjenis demo. */
  demo?: boolean;
}
export const modeOf = (d: Pick<Desk, "demo">): Mode => (d.demo ? "demo" : "live");
export const specOf = (d: Pick<Desk, "specs">, s: string): InstrumentSpec | undefined =>
  d.specs.find((x) => symbolOf(x.instrument) === symbolOf(s));
/** Digit harga dari spesifikasi. Sebelum spesifikasi datang, dari jumlah desimal harga itu sendiri. */
export const digitsOf = (d: Pick<Desk, "specs">, s: string, sample?: Numeric): number =>
  specOf(d, s)?.digits ?? String(sample ?? "").split(".")[1]?.length ?? 2;

export const currencyOf = (d: Pick<Desk, "account">) => d.account?.currency ?? "USD";
export function valueAt(
  d: Desk,
  p: { symbol: string; side: "buy" | "sell"; entry: Numeric; price: Numeric; volume: Numeric },
): number | null {
  const spec = specOf(d, p.symbol);
  if (!spec || !d.account) return null;
  return moneyAt({ ...p, contract: contractSize(spec, d.account, p.price), unitsPerUsd: d.account.accountUnitsPerUsd });
}
export function marginAt(
  d: Desk,
  p: { symbol: string; entry: Numeric; volume: Numeric; maxLeverage?: Numeric },
): number | null {
  const spec = specOf(d, p.symbol);
  if (!spec || !d.account) return null;
  const acctLev = toNumber(d.account.leverage);
  const capLev = toNumber(p.maxLeverage);
  const leverage = acctLev && capLev ? Math.min(acctLev, capLev) : (acctLev ?? capLev);
  return marginFor({
    entry: p.entry,
    volume: p.volume,
    contract: contractSize(spec, d.account, p.entry),
    leverage,
    unitsPerUsd: d.account.accountUnitsPerUsd ?? 1,
  });
}
export const cash = (d: Pick<Desk, "account">, v: Numeric, signed = true) => money(v, currencyOf(d), signed);
export const usd = (v: Numeric, signed = true) => money(v, "USD", signed);

export interface Quote {
  bid: number;
  ask: number;
}
export function quoteOf(q: Pick<TradingQuote, "bid" | "ask"> | null | undefined): Quote | null {
  const [bid, ask] = [toNumber(q?.bid), toNumber(q?.ask)];
  return bid && ask ? { bid, ask } : null;
}
/** Selisih dua harga bisa meninggalkan sisa biner, jadi dibulatkan ke digit instrumen. */
export const spreadText = (q: Quote | null, digits: number) => (q ? price(Math.max(0, q.ask - q.bid), digits) : EMPTY);

/** Emoji, penanda markdown, dan nama mesin AI tidak ditampilkan. Sisa kalimatnya tidak diubah. */
export const plain = (s: string | null | undefined): string =>
  (s ?? "")
    .replace(/\p{Extended_Pictographic}|\u{FE0F}|\u{200D}|\u{20E3}/gu, "")
    .replace(/\*\*|__|`/g, "")
    .replace(/AI Engine \(CLI \/ Hermes\)|\bhermes(?: agent\b)?(?::[\w./:-]*\w)?/gi, "Agent")
    .replace(/^[ \t]*(?:[-•*]|#{1,6})[ \t]+/gm, "")
    .replace(/[ \t]{2,}/g, " ")
    .trim();
