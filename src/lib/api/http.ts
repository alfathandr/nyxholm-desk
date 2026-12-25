import { API } from "../config";
import { token } from "./token";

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
  /* 502 dan 504 datang dari perantara: hasil di engine tidak diketahui. */
  return status === 502 || status === 504
    ? new NoAnswerError(message, status, code, details, retryAfter)
    : new ApiError(message, status, code, details, retryAfter);
}

type Refresher = () => Promise<boolean>;
let refresher: Refresher | null = null;
/** Dipasang oleh lapisan sesi. Mengembalikan true bila token baru sudah tersedia. */
export function onUnauthorized(fn: Refresher | null): void {
  refresher = fn;
}

export interface SendOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  query?: Record<string, string | number | boolean | null | undefined>;
  /** Satu kunci per niat pengguna. Kirim kunci yang sama saat niat yang sama dicoba lagi. */
  idempotencyKey?: string;
  signal?: AbortSignal;
  /** Permintaan milik lapisan sesi sendiri: 401 tidak memicu refresh. */
  noRefresh?: boolean;
  accept?: string;
}

function url(path: string, query: SendOptions["query"]): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(query ?? {})) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  const s = q.toString();
  return `${API}${path}${s ? `?${s}` : ""}`;
}

/** Kirim permintaan dan kembalikan respons yang berhasil. Tidak pernah mengulang aksi yang gagal. */
export async function send(path: string, o: SendOptions = {}): Promise<Response> {
  const method = o.method ?? "GET";
  const key = method === "GET" ? undefined : (o.idempotencyKey ?? crypto.randomUUID());
  const once = async () => {
    const headers: Record<string, string> = { Accept: o.accept ?? "application/json" };
    if (o.body !== undefined) headers["Content-Type"] = "application/json";
    if (key) headers["Idempotency-Key"] = key;
    const t = token.get();
    if (t) headers["Authorization"] = `Bearer ${t}`;
    let res: Response;
    try {
      res = await fetch(url(path, o.query), {
        method,
        headers,
        credentials: "same-origin",
        cache: "no-store",
        redirect: "manual",
        ...(o.body !== undefined ? { body: JSON.stringify(o.body) } : {}),
        ...(o.signal ? { signal: o.signal } : {}),
      });
    } catch (e) {
      if (o.signal?.aborted) throw e;
      throw new NoAnswerError("Tidak ada jawaban dari server", 0);
    }
    /* API tidak pernah mengalihkan. Pengalihan berarti Cloudflare Access meminta login ulang. */
    if (res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400))
      throw new AccessExpiredError("Sesi Cloudflare Access habis. Muat ulang halaman.", res.status);
    return res;
  };
  let res = await once();
  /* 401 ditolak sebelum diproses, jadi aman dikirim ulang sekali dengan kunci yang sama. */
  if (res.status === 401 && !o.noRefresh && refresher && (await refresher())) res = await once();
  if (res.ok) return res;
  throw problem(res.status, await res.json().catch(() => null), Number(res.headers.get("Retry-After")) || undefined);
}

export async function request<T>(path: string, o?: SendOptions): Promise<T> {
  const text = await (await send(path, o)).text();
  if (!text) return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new NoAnswerError("Jawaban server tidak bisa dibaca", 0);
  }
}
