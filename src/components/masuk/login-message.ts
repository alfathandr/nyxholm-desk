import { AccessExpiredError, ApiError, NoAnswerError } from "@/lib/api/http";

export const REFUSED = "Server Nyxholm belum menerima login dari alamat ini.";

/** Pesan kesalahan login dalam bahasa pengguna. Teks gateway untuk login hanya tersedia dalam bahasa Inggris. */
export function loginMessage(e: unknown): string {
  if (e instanceof AccessExpiredError) return e.message;
  if (e instanceof NoAnswerError) return "Server Nyxholm tidak menjawab. Coba lagi.";
  if (e instanceof ApiError) {
    if (e.status === 429) {
      const s = e.retryAfter;
      const wait = !s ? "nanti" : s < 60 ? `dalam ${s} detik` : `dalam ${Math.ceil(s / 60)} menit`;
      return `Terlalu banyak percobaan. Coba lagi ${wait}.`;
    }
    if (e.code === "no_passkey") return "Belum ada passkey. Daftarkan dulu di Nyxholm.";
    if (e.code === "cross_origin_denied") return REFUSED;
    if (e.status === 401) return "Passkey tidak dikenali.";
    return "Login gagal. Coba lagi.";
  }
  const name = e instanceof Error ? e.name : "";
  if (name === "NotAllowedError" || name === "AbortError") return "Login dibatalkan atau waktunya habis.";
  return "Passkey tidak bisa dipakai di browser ini. Coba masuk dari perangkat lain.";
}
