/** Preset modal: mengisi risiko, rugi harian, dan jumlah posisi sesuai modal. Semua angkanya masih bisa diubah. */
export const CAPITALS = [10, 20, 50, 100];
/** Modal kecil butuh bagian lebih besar supaya lot minimum broker masih muat. */
export const shareOf = (capital: number) => (capital <= 20 ? 0.05 : capital <= 50 ? 0.03 : 0.02);
const cents = (n: number) => Math.max(0.01, Math.round(n * 100) / 100);

export interface Caps {
  risk: number;
  loss: number;
  slots: number;
}
export interface Preset extends Caps {
  /** Salah satu angka dipotong oleh batas akun. */
  capped: boolean;
}
export function presetOf(capital: number, caps: Caps): Preset {
  const risk = cents(capital * shareOf(capital));
  const want = { risk, loss: cents(risk * 3), slots: capital <= 50 ? 1 : 2 };
  const out = { risk: Math.min(want.risk, caps.risk), loss: Math.min(want.loss, caps.loss), slots: Math.min(want.slots, caps.slots) };
  return { ...out, capped: out.risk < want.risk || out.loss < want.loss || out.slots < want.slots };
}
