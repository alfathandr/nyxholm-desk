import { request } from "./http";

/** Satu engine yang seharusnya berjalan. Nilai yang tidak dilaporkan bernilai null. */
export interface EngineHealth {
  userName: string;
  /** Kosong: engine admin tanpa akun Exness. */
  accountAlias: string;
  state: "running" | "starting" | "no_memory" | "unknown";
  rssBytes: number;
  restarts: number;
  uptimeSeconds: number;
  feed: {
    status: "connected" | "reconnecting" | "connecting" | "error" | "not_configured";
    reconnects: number;
    priceAgeSeconds: number | null;
  } | null;
}
export interface SystemHealth {
  version: string;
  build: string;
  database: { bytes: number };
  /** false bila container engine diam beberapa detik terakhir. */
  supervisorReporting: boolean;
  memoryAvailableBytes: number | null;
  maxEngineBytes: number | null;
  engines: EngineHealth[];
  /** null bila belum ada cadangan yang tercatat. */
  backup: { finishedAt: string; bytes: number } | null;
}

export const healthApi = {
  get: (signal?: AbortSignal) => request<SystemHealth>("/system/health", signal ? { signal } : {}),
};
