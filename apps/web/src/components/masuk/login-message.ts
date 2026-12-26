import { ApiError, NoAnswerError } from "@/lib/api/http";

export const REFUSED = "Server Nyxholm belum menerima login dari alamat ini.";

/** Alasan dari server ditampilkan apa adanya. Server tidak menyebut apakah emailnya terdaftar. */
export function loginMessage(e: unknown): string {
  /* Penolakan dari Exness memakai status 502, tetapi alasannya pasti. */
  if (e instanceof ApiError && e.code === "trading_engine_rejected") return e.message.replace(/^Trading engine rejected the request: /, "");
  if (e instanceof NoAnswerError || !(e instanceof ApiError)) return "Server Nyxholm tidak menjawab. Coba lagi.";
  if (e.code === "cross_origin_denied") return REFUSED;
  if (e.status === 429) {
    const s = e.retryAfter;
    if (!s) return "Terlalu banyak percobaan. Coba lagi nanti.";
    return `Terlalu banyak percobaan. Coba lagi dalam ${s < 60 ? `${s} detik` : `${Math.ceil(s / 60)} menit`}.`;
  }
  return e.message;
}
