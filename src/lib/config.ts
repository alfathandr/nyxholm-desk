/**
 * Path aplikasi di dalam hostnya. Kosong berarti di root. Ditetapkan saat build lewat NYXTRADE_BASE_PATH,
 * misalnya "/nyxtrade" bila satu host dengan Nyxholm lama. Semua pemakai path membaca dari sini.
 */
export const BASE_PATH = process.env.NYXTRADE_BASE_PATH ?? "";

/** API Nyxholm berada di luar BASE_PATH, pada origin yang sama. */
export const API = "/v1";
