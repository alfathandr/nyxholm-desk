import { toNumber, type Numeric } from "./format";
import type { InstrumentSpec } from "./api/types/market";
import type { TradingAccount } from "./api/types/trading";

/** Akun sen memakai kontrak 1/100. Daftarnya sama dengan web Nyxholm. */
const CENT = new Set(["USC", "EUC", "GBC", "CHC", "AUC", "CAC", "IDC", "VNC", "JPC", "THC"]);

/**
 * Ukuran kontrak yang berlaku untuk satu instrumen. Nilai dari akun dipakai bila cocok dengan kontrak
 * standar atau sen instrumen itu, karena akun hanya mengirim kontrak instrumen aktif.
 */
export function contractSize(spec: InstrumentSpec, account: Pick<TradingAccount, "contractSize" | "currency">): number | null {
  const sent = toNumber(account.contractSize);
  const near = (n: number | null) => sent !== null && n !== null && Math.abs(sent - n) <= n * 0.01;
  if (near(spec.contractSize) || near(spec.centContractSize)) return sent;
  return CENT.has(account.currency.toUpperCase()) ? spec.centContractSize : spec.contractSize;
}

export interface MoneyAt {
  side: "buy" | "sell";
  entry: Numeric;
  price: Numeric;
  volume: Numeric;
  contract: number | null;
  /** Nilai satu USD dalam mata uang akun. Semua instrumen Nyxholm berkuotasi USD. */
  unitsPerUsd: Numeric;
}
/** Perkiraan untung atau rugi kotor dalam mata uang akun bila posisi ditutup di `price`. Tanpa komisi dan swap. */
export function moneyAt(p: MoneyAt): number | null {
  const [entry, price, volume, units] = [toNumber(p.entry), toNumber(p.price), toNumber(p.volume), toNumber(p.unitsPerUsd)];
  if (entry === null || price === null || volume === null || p.contract === null || !units || units <= 0) return null;
  return (p.side === "buy" ? price - entry : entry - price) * volume * p.contract * units;
}

/** Rasio jarak TP terhadap jarak SL. Null bila SL atau TP berada di sisi yang salah. */
export function riskReward(side: "buy" | "sell", entry: Numeric, sl: Numeric, tp: Numeric): number | null {
  const [e, s, t] = [toNumber(entry), toNumber(sl), toNumber(tp)];
  if (e === null || s === null || t === null) return null;
  const d = side === "buy" ? 1 : -1;
  const [risk, reward] = [(e - s) * d, (t - e) * d];
  return risk > 0 && reward > 0 ? reward / risk : null;
}
