import { API } from "../config";
import { ApiError } from "./http";
import { tradingApi } from "./trading";
import type { TradingWsMessage } from "./types/market";

/** `stopped` berarti sesi ditolak, dan menyambung ulang tidak akan berhasil tanpa login. */
export type SocketState = "connecting" | "open" | "retrying" | "stopped";

export interface SocketHandlers {
  onMessage: (m: TradingWsMessage) => void;
  onState: (s: SocketState, error?: unknown) => void;
}

/** 1, 2, 4, 8, lalu 15 detik, ditambah sampai 0,5 detik acak supaya semua klien tidak kembali bersamaan. */
export const backoff = (attempt: number) => Math.min(15_000, 1000 * 2 ** Math.min(attempt, 4)) + Math.random() * 500;

/** Engine mengirim denyut tiap 3 detik saat tidak ada data lain. */
export const SILENCE_MS = 8_000;

/** Sambungan harga langsung. Setiap percobaan memakai tiket baru, karena tiket hanya berlaku sekali. */
export function openSocket(h: SocketHandlers): () => void {
  let closed = false;
  let ws: WebSocket | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let attempt = 0;
  let watchdog: ReturnType<typeof setTimeout> | undefined;
  /* Baru berlaku setelah engine terbukti mengirim denyut. */
  let beats = false;

  const retry = () => {
    clearTimeout(watchdog);
    if (closed) return;
    h.onState("retrying");
    timer = setTimeout(() => void connect(), backoff(attempt++));
  };
  const connect = async () => {
    if (closed) return;
    if (attempt === 0) h.onState("connecting");
    let ticket: string;
    try {
      ({ ticket } = await tradingApi.wsTicket());
    } catch (e) {
      if (closed) return;
      if (e instanceof ApiError && (e.status === 401 || e.status === 403)) return h.onState("stopped", e);
      return retry();
    }
    if (closed) return;
    const s = new WebSocket(
      `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${API}/trading/ws?ticket=${encodeURIComponent(ticket)}`,
    );
    ws = s;
    const watch = () => {
      clearTimeout(watchdog);
      if (!beats) return;
      watchdog = setTimeout(() => {
        /* Sambungan mati diam-diam. `onclose` bisa baru datang semenit kemudian, jadi tidak ditunggu. */
        s.onmessage = s.onopen = s.onclose = null;
        s.close();
        retry();
      }, SILENCE_MS);
    };
    s.onmessage = (e) => {
      if (closed || typeof e.data !== "string") return;
      let m: TradingWsMessage;
      try {
        m = JSON.parse(e.data) as TradingWsMessage;
      } catch {
        return;
      }
      attempt = 0;
      if (m.type === "ping") beats = true;
      watch();
      if (m.type !== "ping") h.onMessage(m);
    };
    s.onopen = () => {
      if (!closed) h.onState("open");
    };
    s.onclose = retry;
  };
  void connect();
  return () => {
    closed = true;
    clearTimeout(timer);
    clearTimeout(watchdog);
    ws?.close();
  };
}
