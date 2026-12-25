import { useSyncExternalStore } from "react";
import { authApi, type DeviceRequest, type SessionTokens } from "./api/auth";
import { AccessExpiredError, ApiError, onUnauthorized } from "./api/http";
import { token } from "./api/token";

/**
 * `unreachable`: server tidak menjawab saat aplikasi dibuka, jadi status login belum diketahui.
 * `access-expired`: Cloudflare Access meminta login ulang, hanya bisa lewat muat ulang halaman.
 * `no-access`: gateway tidak menerima bukti login Cloudflare Access, jadi host ini belum masuk aplikasi Access Nyxholm.
 */
export type SessionPhase = "loading" | "anonymous" | "authenticated" | "unreachable" | "access-expired" | "no-access";
export interface SessionState {
  phase: SessionPhase;
  /** false: akun Nyxholm belum punya passkey, dan pendaftarannya dilakukan di Nyxholm lama. */
  hasPasskey: boolean;
  /** Gateway menolak origin ini, jadi semua cara masuk akan gagal. */
  refused: boolean;
}

/**
 * Cookie refresh dipakai bersama Nyxholm lama dan berputar setiap kali dipakai. Bila aplikasi lain baru saja memutarnya,
 * server menjawab 409 `refresh_race` selama 10 detik, lalu menganggapnya pencurian dan mencabut semua sesi.
 * Total jeda di sini harus jauh di bawah 10 detik.
 */
const RACE_DELAYS = [300, 700, 1500, 2500];
const RETRY_DELAY = 5000;
const LOCK = "nyxtrade.session";

let state: SessionState = { phase: "loading", hasPasskey: true, refused: false };
const listeners = new Set<() => void>();
function set(next: Partial<SessionState>): void {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** Satu perubahan sesi pada satu waktu untuk semua tab aplikasi ini. */
let queue: Promise<unknown> = Promise.resolve();
function exclusive<T>(fn: () => Promise<T>): Promise<T> {
  if (typeof navigator !== "undefined" && navigator.locks) return navigator.locks.request(LOCK, fn) as Promise<T>;
  const run = queue.then(fn, fn);
  queue = run.catch(() => undefined);
  return run;
}

let timer: ReturnType<typeof setTimeout> | undefined;
let renewAt = 0;
function plan(ms: number): void {
  clearTimeout(timer);
  renewAt = Date.now() + ms;
  timer = setTimeout(() => void renew(), ms);
}

function signIn(t: SessionTokens): void {
  const expiresAt = Date.parse(t.expiresAt);
  token.set(t.accessToken, expiresAt);
  plan(Math.max((expiresAt - Date.now()) * 0.8, 1000));
  set({ phase: "authenticated", hasPasskey: true, refused: false });
}

function signOut(phase: SessionPhase = "anonymous"): void {
  clearTimeout(timer);
  token.clear();
  set({ phase });
}

async function refreshOnce(): Promise<boolean> {
  for (let i = 0; ; i++) {
    try {
      signIn(await authApi.refresh());
      return true;
    } catch (e) {
      if (e instanceof AccessExpiredError) return (signOut("access-expired"), false);
      const race = e instanceof ApiError && e.code === "refresh_race";
      const delay = RACE_DELAYS[i];
      if (race && delay !== undefined) {
        await sleep(delay);
        continue;
      }
      /* 403: gateway belum menerima origin ini. Layar login yang menjelaskannya, bukan "server tidak menjawab". */
      if (race || (e instanceof ApiError && (e.status === 401 || e.code === "cross_origin_denied"))) {
        set({ refused: e instanceof ApiError && e.code === "cross_origin_denied" });
        try {
          set({ hasPasskey: (await authApi.status()).hasPasskey });
        } catch (x) {
          /* Status terbuka tanpa sesi. 401 di sini hanya datang dari pemeriksaan Access di gateway. */
          if (x instanceof ApiError && x.status === 401) return (signOut("no-access"), false);
        }
        return (signOut(), false);
      }
      /* Server tidak menjawab. Sesi yang sudah berjalan tidak dianggap berakhir, cukup dicoba lagi. */
      if (state.phase === "authenticated") plan(RETRY_DELAY);
      else set({ phase: "unreachable" });
      return false;
    }
  }
}

let running: Promise<boolean> | null = null;
/** Perbarui access token. Pemanggil yang bersamaan mendapat hasil yang sama. */
export function renew(): Promise<boolean> {
  running ??= exclusive(refreshOnce).finally(() => (running = null));
  return running;
}

let channel: BroadcastChannel | undefined;
const tell = (event: "masuk" | "keluar") => channel?.postMessage(event);

let users = 0;
/** Pulihkan sesi dari cookie dan jaga tetap hidup. Mengembalikan fungsi untuk berhenti. */
export function startSession(): () => void {
  if (users++ === 0) {
    onUnauthorized(renew);
    if (typeof BroadcastChannel !== "undefined") {
      channel = new BroadcastChannel(LOCK);
      channel.onmessage = (e) => {
        if (e.data === "keluar") signOut();
        else if (state.phase !== "authenticated") void renew();
      };
    }
    document.addEventListener("visibilitychange", wake);
    window.addEventListener("online", wake);
    void renew();
  }
  return () => {
    if (--users > 0) return;
    onUnauthorized(null);
    channel?.close();
    channel = undefined;
    document.removeEventListener("visibilitychange", wake);
    window.removeEventListener("online", wake);
    clearTimeout(timer);
  };
}

/** Timer berhenti saat perangkat tidur, jadi jadwalnya diperiksa lagi saat halaman dibuka kembali. */
function wake(): void {
  if (document.visibilityState !== "visible") return;
  if (state.phase === "unreachable" || (state.phase === "authenticated" && Date.now() >= renewAt)) void renew();
}

export async function loginWithPasskey(rememberDevice: boolean): Promise<void> {
  const credential = await authApi.assertPasskey();
  signIn(await exclusive(() => authApi.finishLogin(credential, rememberDevice)));
  tell("masuk");
}

/** Satu kali tanya. Saat disetujui, sesi langsung terpasang. */
export async function pollDevice(device: DeviceRequest): Promise<"pending" | "expired" | "rejected" | "approved"> {
  const r = await exclusive(() => authApi.devicePoll(device));
  if (r.status === "approved") {
    signIn(r);
    tell("masuk");
  }
  return r.status;
}

/** Berlaku juga untuk Nyxholm lama bila hostnya sama, karena cookie sesinya satu. Gagal berarti sesi di server masih hidup. */
export async function logout(): Promise<void> {
  try {
    await authApi.logout();
  } catch (e) {
    if (!(e instanceof ApiError && e.status === 401)) throw e;
  }
  signOut();
  tell("keluar");
}

export const sessionState = (): SessionState => state;
const subscribe = (l: () => void) => {
  listeners.add(l);
  return () => void listeners.delete(l);
};
const SERVER: SessionState = { phase: "loading", hasPasskey: true, refused: false };
export const useSession = (): SessionState => useSyncExternalStore(subscribe, sessionState, () => SERVER);
