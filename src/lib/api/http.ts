import { API } from "../config";
import { AccessExpiredError, NoAnswerError, problem } from "./errors";
import { token } from "./token";

export * from "./errors";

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
