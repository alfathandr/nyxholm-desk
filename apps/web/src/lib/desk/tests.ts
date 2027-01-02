/** Kalimat untuk hasil uji dan rapor sinyal. Angkanya dihitung engine. */
import type { PeriodVerdict, ReplayResult, TestCosts, TestStats } from "@/lib/api/types/bots";
import { EMPTY, price } from "@/lib/format";

export const inR = (v: number | null | undefined) => (v === null || v === undefined ? EMPTY : `${v > 0 ? "+" : ""}${price(v, 2)}R`);
export const percent = (v: number | null | undefined) => (v === null || v === undefined ? EMPTY : `${price(v * 100, 0)}%`);

/** Kesimpulan satu kelompok. Di bawah batas sampel tidak pernah disebut bagus atau buruk. */
export function worth(s: TestStats): { text: string; tone: "up" | "down" | "muted" } {
  if (!s.trades) return { text: "Belum ada sinyal", tone: "muted" };
  if (!s.sufficientSample) return { text: `Baru ${s.trades} dari minimal ${s.minSample}, belum bisa menjadi pegangan`, tone: "muted" };
  const avg = s.expectancyR ?? 0;
  return avg > 0 ? { text: "Untung setelah biaya", tone: "up" } : { text: avg < 0 ? "Rugi setelah biaya" : "Impas setelah biaya", tone: "down" };
}

export const PERIOD_TEXT: Record<PeriodVerdict, { text: string; warn: boolean }> = {
  few_trades: { text: "Salah satu bagian belum punya cukup trade untuk dibandingkan.", warn: true },
  both_positive: { text: "Untung di kedua bagian.", warn: false },
  only_first: { text: "Untung di bagian lama, tidak di bagian baru. Setelan ini mungkin hanya cocok dengan masa lalu.", warn: true },
  only_second: { text: "Rugi di bagian lama, untung di bagian baru. Hasilnya belum konsisten.", warn: true },
  both_negative: { text: "Rugi di kedua bagian.", warn: true },
};

/** Biaya yang dipakai, dan yang tidak diketahui. */
export function costText(c: TestCosts, digits: number): string[] {
  const lot = `$${price(c.commissionPerLotUsd, 2)} per lot`;
  return [
    c.commissionSource === "live" ? `Komisi ${lot}, dari akun Anda.` : `Komisi ${lot}, dari daftar tarif karena akun tidak mengirimnya.`,
    c.stopSlippage === null
      ? `Selisih harga saat Stop Loss kena belum dihitung: baru ${c.slippageSample} dari ${c.slippageMinSample} trade untuk mengukurnya.`
      : `Selisih harga saat Stop Loss kena ${price(c.stopSlippage, digits)}, nilai tengah dari ${c.slippageSample} trade bot di akun ini.`,
  ];
}

export function liveText(live: NonNullable<ReplayResult["live"]>): { text: string; warn: boolean } {
  const n = live.results.trades;
  switch (live.verdict) {
    case "below":
      return { text: "Hasil sungguhan lebih buruk dari uji, melebihi yang wajar karena kebetulan. Periksa bot ini.", warn: true };
    case "above":
      return { text: "Hasil sungguhan lebih baik dari uji, melebihi yang wajar karena kebetulan.", warn: false };
    case "in_line":
      return { text: "Hasil sungguhan masih sejalan dengan uji.", warn: false };
    default:
      return {
        text: n
          ? `Baru ${n} trade sungguhan di rentang ini. Perbandingan butuh minimal ${live.results.minSample} di uji dan di trade sungguhan.`
          : "Bot ini belum menutup trade sungguhan di rentang ini.",
        warn: false,
      };
  }
}
