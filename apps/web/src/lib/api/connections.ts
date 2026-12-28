import { ApiError, request } from "./http";

const read = (signal?: AbortSignal) => (signal ? { signal } : {});

/** Jenis notifikasi, sama dengan kategori event di gateway. */
export type NoticeKind = "execution" | "ratchet" | "audit_cooldown" | "system_health" | "alarm" | "daily_report";
export interface NotifySettings {
  accountId?: string;
  enabled: boolean;
  /** Nomor pertama untuk kompatibilitas mundur. */
  number?: string;
  /** Daftar nomor WhatsApp (angka dengan kode negara) per akun Exness, maksimal 10. */
  numbers: string[];
  categories: NoticeKind[];
}
export interface NotifyConfig {
  config: NotifySettings & { updatedAt: number };
  available: NoticeKind[];
  /** false sampai admin menyambungkan OpenWA dan memilih sesi pengirim. */
  ready: boolean;
}

const NOTIFY = "/trading/notifications";
export const notifyApi = {
  get: (accountIdOrSignal?: string | AbortSignal, maybeSignal?: AbortSignal) => {
    const accountId = typeof accountIdOrSignal === "string" ? accountIdOrSignal : "";
    const signal = typeof accountIdOrSignal === "string" ? maybeSignal : accountIdOrSignal;
    const qs = accountId ? `?accountId=${encodeURIComponent(accountId)}` : "";
    return request<NotifyConfig>(`${NOTIFY}/config${qs}`, read(signal));
  },
  save: (body: NotifySettings) => request<NotifyConfig>(`${NOTIFY}/config`, { method: "PUT", body }),
  /** Dikirim ke semua nomor yang tersimpan pada akun Exness terkait. */
  test: (accountId?: string) =>
    request<{ ok: boolean; sentTo?: string[]; sentCount?: number; failedCount?: number }>(`${NOTIFY}/test`, {
      method: "POST",
      body: accountId ? { accountId } : {},
    }),
};

/** Kunci API tidak pernah dikirim balik oleh server. */
export interface WaConnection {
  connected: boolean;
  url?: string;
  allowPrivate?: boolean;
  session?: string;
}
export interface WaSession {
  id: string;
  name: string;
  phone?: string;
  status: "connected" | "connecting" | "qr" | "stopped" | "disconnected";
}
export interface WaInput {
  url: string;
  apiKey: string;
  allowPrivate: boolean;
}
export const waApi = {
  get: (s?: AbortSignal) => request<WaConnection>("/wa/connection", read(s)),
  save: (body: WaInput) => request<WaConnection>("/wa/connection", { method: "PUT", body }),
  remove: () => request<undefined>("/wa/connection", { method: "DELETE" }),
  /** Tanpa kunci: memeriksa sambungan yang tersimpan. */
  test: () => request<{ version: string }>("/wa/connection/test", { method: "POST", body: {} }),
  sessions: (s?: AbortSignal) => request<{ items: WaSession[] }>("/wa/sessions", read(s)).then((r) => r.items),
  use: (session: string) => request<WaConnection>("/wa/session", { method: "PUT", body: { session } }),
};

export interface HermesProfile {
  id: string;
  name: string;
  slug: string;
  description: string;
  color: string;
  baseUrl: string;
  allowPrivate: boolean;
  defaultProvider: string;
  defaultModel: string;
  reasoningEffort: string;
  serviceTier: string;
  systemPrompt: string;
  isDefault: boolean;
}
/** `apiKey` kosong saat mengubah berarti kunci yang tersimpan tetap dipakai. */
export type HermesInput = Pick<HermesProfile, "name" | "slug" | "baseUrl" | "allowPrivate" | "defaultModel"> & { apiKey: string };
export interface HermesTest {
  ok: boolean;
  model?: string;
  models?: string[];
  error?: string;
}
export interface AiConfig {
  config: { hermesProfileId: string };
  activeSummary: string;
  ready: boolean;
}
const at = (id: string) => `/hermes/profiles/${encodeURIComponent(id)}`;
/** Hermes menjawab 200 walau tesnya gagal. Alasannya ada di dalam jawaban. */
const passed = (r: HermesTest) => {
  if (!r.ok) throw new ApiError(r.error || "Hermes tidak lolos tes.", 422, "hermes_test_failed");
  return r;
};
export const hermesApi = {
  list: (s?: AbortSignal) => request<{ items: HermesProfile[] | null }>("/hermes/profiles", read(s)).then((r) => r.items ?? []),
  create: (body: HermesInput) => request<HermesProfile>("/hermes/profiles", { method: "POST", body }),
  /** Server menyimpan semuanya sekaligus, jadi isian yang tidak ditampilkan ikut dikirim ulang. */
  update: (p: HermesProfile, body: HermesInput) => request<HermesProfile>(at(p.id), { method: "PUT", body: { ...p, ...body } }),
  remove: (id: string) => request<undefined>(at(id), { method: "DELETE" }),
  test: (id: string) => request<HermesTest>(`${at(id)}/test`, { method: "POST", body: {} }).then(passed),
  /** Memeriksa isian yang belum disimpan. */
  try: (v: HermesInput) =>
    request<HermesTest>("/hermes/test", {
      method: "POST",
      body: { baseUrl: v.baseUrl, slug: v.slug, apiKey: v.apiKey, allowPrivate: v.allowPrivate },
    }).then(passed),
  ai: (s?: AbortSignal) => request<AiConfig>("/trading/ai/config", read(s)),
  use: (id: string) =>
    request<AiConfig>("/trading/ai/config", {
      method: "PUT",
      body: { mode: "hermes", hermesProfileId: id, hermesModel: "", hermesProvider: "" },
    }),
};

const REASONS: Record<string, string> = {
  invalid_notification_settings: "Nomor WhatsApp tidak valid. Contoh: 0812 3456 7890.",
  notification_number_missing: "Simpan nomor WhatsApp Anda dulu.",
  whatsapp_not_connected: "OpenWA belum tersambung atau sesi pengirimnya belum dipilih.",
  whatsapp_refused: "WhatsApp menolak pesan ke nomor ini. Periksa nomornya.",
  whatsapp_unavailable: "Layanan WhatsApp sedang tidak menjawab. Coba lagi nanti.",
  whatsapp_key_rejected: "API key ditolak OpenWA.",
  whatsapp_session_unknown: "Sesi ini sudah tidak ada di OpenWA. Muat ulang daftarnya.",
  hermes_key_rejected: "API key ditolak Hermes.",
  bad_request: "Isian ditolak. Periksa alamatnya: harus https, atau http bila jaringan privat dinyalakan.",
  upstream_failed: "Alamat ini tidak menjawab. Periksa alamat dan layanannya.",
};
/** Kalimat dari Hermes yang paling sering muncul. Sisanya ditampilkan apa adanya. */
const HERMES: [RegExp, string][] = [
  [/unreachable|upstream is unavailable|timed out/i, "Alamat Hermes tidak menjawab. Periksa alamat dan layanannya."],
  [/rejected the API key/i, "API key ditolak Hermes. Periksa apakah kuncinya milik profil ini."],
  [/not listed/i, "Model itu tidak ada di daftar model Hermes."],
  [/profile is unavailable/i, "Profil atau alamat Hermes tidak ditemukan."],
  [/did not return JSON/i, "Alamat itu bukan API Hermes."],
];
/** Alasan yang bisa dibaca pengguna, atau null bila bukan milik sambungan ini. */
export function connectionReason(e: unknown): string | null {
  if (!(e instanceof ApiError)) return null;
  if (e.code === "hermes_test_failed") return HERMES.find(([re]) => re.test(e.message))?.[1] ?? `Tes gagal: ${e.message}`;
  return REASONS[e.code ?? ""] ?? null;
}
