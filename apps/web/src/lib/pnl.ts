import { toNumber, type Numeric } from "./format";
import type { InstrumentSpec } from "./api/types/market";
import type { TradingAccount } from "./api/types/trading";

/** Akun sen memakai kontrak 1/100. Daftarnya sama dengan web Nyxholm. */
const CENT = new Set(["USC", "EUC", "GBC", "CHC", "AUC", "CAC", "IDC", "VNC", "JPC", "THC"]);

/**
 * Ukuran kontrak yang berlaku untuk satu instrumen. Nilai dari akun dipakai bila cocok dengan kontrak
 * standar atau sen instrumen itu, karena akun hanya mengirim kontrak instrumen aktif.
 *
 * Hasilnya selalu nilai USD per 1,00 gerak harga. Untuk kuotasi yen, untung dalam yen dibagi harga keluar
 * (`exit`), dan nilai dari akun tidak dipakai karena sudah dikonversi dengan kurs lain.
 */
export function contractSize(spec: InstrumentSpec, account: Pick<TradingAccount, "contractSize" | "currency">, exit?: Numeric): number | null {
  const own = CENT.has(account.currency.toUpperCase()) ? spec.centContractSize : spec.contractSize;
  if (spec.quoteCurrency !== "USD") {
    const rate = toNumber(exit);
    return own !== null && rate !== null && rate > 0 ? own / rate : null;
  }
  const sent = toNumber(account.contractSize);
  const near = (n: number | null) => sent !== null && n !== null && Math.abs(sent - n) <= n * 0.01;
  if (near(own)) return sent;
  return own;
}

export interface MoneyAt {
  side: "buy" | "sell";
  entry: Numeric;
  price: Numeric;
  volume: Numeric;
  contract: number | null;
  /** Nilai satu USD dalam mata uang akun. */
  unitsPerUsd: Numeric;
}
/** Perkiraan untung atau rugi kotor dalam mata uang akun bila posisi ditutup di `price`. Tanpa komisi dan swap. */
export function moneyAt(p: MoneyAt): number | null {
  const [entry, price, volume, units] = [toNumber(p.entry), toNumber(p.price), toNumber(p.volume), toNumber(p.unitsPerUsd)];
  if (entry === null || price === null || volume === null || p.contract === null || !units || units <= 0) return null;
  return (p.side === "buy" ? price - entry : entry - price) * volume * p.contract * units;
}

export interface MarginAt {
  entry: Numeric;
  volume: Numeric;
  contract: number | null;
  leverage: Numeric;
  /** Nilai satu USD dalam mata uang akun. */
  unitsPerUsd: Numeric;
}
/** Perkiraan margin yang dibutuhkan dalam mata uang akun. Null bila leverage atau spesifikasi tidak tersedia. */
export function marginFor(p: MarginAt): number | null {
  const [entry, volume, leverage, units] = [
    toNumber(p.entry),
    toNumber(p.volume),
    toNumber(p.leverage),
    toNumber(p.unitsPerUsd),
  ];
  if (entry === null || volume === null || p.contract === null || leverage === null || !units) return null;
  if (!(entry > 0) || !(volume > 0) || !(p.contract > 0) || !(leverage > 0) || !(units > 0)) return null;
  return (volume * p.contract * entry * units) / leverage;
}

/** Rasio jarak TP terhadap jarak SL. Null bila SL atau TP berada di sisi yang salah. */
export function riskReward(side: "buy" | "sell", entry: Numeric, sl: Numeric, tp: Numeric): number | null {
  const [e, s, t] = [toNumber(entry), toNumber(sl), toNumber(tp)];
  if (e === null || s === null || t === null) return null;
  const d = side === "buy" ? 1 : -1;
  const [risk, reward] = [(e - s) * d, (t - e) * d];
  return risk > 0 && reward > 0 ? reward / risk : null;
}
