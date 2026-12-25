/**
 * Path aplikasi di dalam hostnya. Kosong berarti di root. Ditetapkan saat build lewat NYXTRADE_BASE_PATH,
 * misalnya "/nyxtrade" bila satu host dengan Nyxholm lama. Semua pemakai path membaca dari sini.
 */
export const BASE_PATH = process.env.NYXTRADE_BASE_PATH ?? "";

/**
 * Alamat Nyxholm lama, untuk pendaftaran passkey dan persetujuan perangkat yang hanya ada di sana.
 * Kosong bila aplikasi ini dipasang di dalam host yang sama.
 */
export const NYXHOLM = BASE_PATH ? "" : "https://app.alfathandr.tech";

/** API Nyxholm berada di luar BASE_PATH, pada origin yang sama dengan halaman. */
export const API = "/v1";

/** Penanda build, dibuat di next.config.ts. Dipakai untuk mengenali versi baru. */
export const BUILD = process.env.NYXTRADE_BUILD ?? "dev";
