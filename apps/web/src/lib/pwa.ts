/** Service worker, banner versi baru, dan ajakan memasang. Aplikasi tetap berfungsi penuh bila semuanya tidak ada. */
import { useSyncExternalStore } from "react";
import { BASE_PATH, BUILD } from "./config";

interface InstallEvent extends Event {
  prompt: () => Promise<unknown>;
}
interface Pwa {
  /** Versi baru sudah terunduh dan menunggu persetujuan. */
  update: boolean;
  /** `prompt`: browser punya dialog pemasangan. `ios`: hanya bisa lewat menu Bagikan. */
  install: "prompt" | "ios" | null;
}
const START: Pwa = { update: false, install: null };
let state = START;
const listeners = new Set<() => void>();
function set(next: Partial<Pwa>): void {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}
export const usePwa = (): Pwa =>
  useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => void listeners.delete(l);
    },
    () => state,
    () => START,
  );

let prompt: InstallEvent | null = null;
export async function install(): Promise<void> {
  const p = prompt;
  prompt = null;
  set({ install: null });
  await p?.prompt();
}

const standalone = () =>
  matchMedia("(display-mode: standalone)").matches || (navigator as { standalone?: boolean }).standalone === true;
/** iPad memperkenalkan diri sebagai Mac, tetapi hanya iPad yang punya layar sentuh. */
export const isIos = (ua: string, touch: number) => /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && touch > 1);

const ask = (w: ServiceWorker): Promise<string | null> =>
  new Promise((ok) => {
    const c = new MessageChannel();
    c.port1.onmessage = (e) => ok(String(e.data));
    setTimeout(() => ok(null), 2000);
    w.postMessage("versi", [c.port2]);
  });

let registration: ServiceWorkerRegistration | undefined;
let accepted = false;
let dismissed: string | null = null;
let offered: string | null = null;
function offer(version: string | null): void {
  if (version === BUILD) return set({ update: false });
  if (!version || version === dismissed) return;
  offered = version;
  set({ update: true });
}
/** Halaman yang baru dimuat bisa sudah memakai versi baru. Service worker-nya diaktifkan tanpa bertanya. */
async function lookAtWaiting(): Promise<void> {
  const w = registration?.waiting;
  if (!w) return;
  const version = await ask(w);
  if (version === BUILD) w.postMessage("pakai");
  else offer(version);
}
export function applyUpdate(): void {
  accepted = true;
  const w = registration?.waiting;
  if (!w) return location.reload();
  w.postMessage("pakai");
  setTimeout(() => location.reload(), 3000);
}
export function postponeUpdate(): void {
  dismissed = offered;
  set({ update: false });
}

const HOUR = 3_600_000;
let started = false;
export function startPwa(): void {
  if (started) return;
  started = true;
  window.addEventListener("beforeinstallprompt", (e) => {
    /* Tanpa ini Chrome di Android menampilkan ajakannya sendiri di atas layar. */
    e.preventDefault();
    prompt = e as InstallEvent;
    set({ install: "prompt" });
  });
  window.addEventListener("appinstalled", () => {
    prompt = null;
    set({ install: null });
  });
  if (isIos(navigator.userAgent, navigator.maxTouchPoints) && !standalone()) set({ install: "ios" });

  if (process.env.NODE_ENV !== "production" || !("serviceWorker" in navigator)) return;
  const sw = navigator.serviceWorker;
  sw.addEventListener("controllerchange", () => {
    if (accepted) return location.reload();
    /* Tab lain sudah menyetujui versi baru. Tab ini tidak dimuat ulang paksa. */
    if (sw.controller) void ask(sw.controller).then(offer);
  });
  const update = () => registration?.update().then(lookAtWaiting, () => undefined);
  void sw
    .register(`${BASE_PATH}/sw.js`, { scope: `${BASE_PATH}/`, updateViaCache: "none" })
    .then((r) => {
      registration = r;
      r.addEventListener("updatefound", () => {
        const w = r.installing;
        w?.addEventListener("statechange", () => w.state === "installed" && void lookAtWaiting());
      });
      void update();
      setInterval(() => void update(), HOUR);
      document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && void update());
    })
    .catch(() => undefined);
}
