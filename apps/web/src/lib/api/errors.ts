/** Error dari API. `message` siap ditampilkan, `details` memuat semua pelanggaran bila ada lebih dari satu. */
export class ApiError extends Error {
  override readonly name: string = "ApiError";
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
    readonly details: string[] = [],
    /** Detik dari header Retry-After, bila server mengirimnya. */
    readonly retryAfter?: number,
  ) {
    super(message);
  }
}

/**
 * Permintaan tidak mendapat jawaban yang jelas. Untuk aksi tulis, order mungkin sudah masuk:
 * muat ulang posisi dan order, jangan mengirim ulang otomatis.
 */
export class NoAnswerError extends ApiError {
  override readonly name = "NoAnswerError";
}

/** Sesi Cloudflare Access habis. Hanya muat ulang halaman penuh yang bisa memperbaikinya. */
export class AccessExpiredError extends ApiError {
  override readonly name = "AccessExpiredError";
}

function lines(value: unknown): string[] {
  if (value == null || value === "") return [];
  if (typeof value === "string") return [value];
  if (Array.isArray(value)) return value.flatMap(lines);
  if (typeof value === "object") {
    const v = value as Record<string, unknown>;
    const path = typeof v["path"] === "string" ? v["path"] : Array.isArray(v["loc"]) ? v["loc"].join(".") : "";
    const text = typeof v["message"] === "string" ? v["message"] : typeof v["msg"] === "string" ? v["msg"] : JSON.stringify(v);
    return [path ? `${path}: ${text}` : text];
  }
  return [String(value)];
}

/** Urutan baca: `errors`, `detail`, `title`, `message`, `error`. Gateway memindahkan alasan engine ke `title`. */
export function problem(status: number, body: unknown, retryAfter?: number): ApiError {
  const p = (body && typeof body === "object" ? body : {}) as Record<string, unknown>;
  const details = [...lines(p["errors"]), ...lines(p["detail"])];
  const text = [p["title"], p["message"], p["error"]].find((v): v is string => typeof v === "string" && v !== "");
  const code = typeof p["code"] === "string" ? p["code"] : undefined;
  const message = details[0] ?? text ?? `Permintaan gagal (HTTP ${status})`;
  /* 502 dan 504 datang dari perantara, dan database engine bisa mati setelah order terkirim: hasilnya tidak diketahui. */
  return status === 502 || status === 504 || code === "database_unavailable"
    ? new NoAnswerError(message, status, code, details, retryAfter)
    : new ApiError(message, status, code, details, retryAfter);
}
