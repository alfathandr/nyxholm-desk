import { useSyncExternalStore } from "react";

/** Sama dengan `zoom` di styles/layar.css. Tinggi layar dan tinggi chart dihitung dengannya. */
export const UI_ZOOM = 0.92;

export type Layout = "mobile" | "tablet" | "desktop";
export interface Screen {
  layout: Layout;
  /** Hanya berarti di tablet. */
  land: boolean;
  /** Dalam ukuran tata letak, jadi sudah dibagi UI_ZOOM. */
  height: number;
}
export function screenOf(w: number, h: number): Screen {
  /* Ponsel yang diputar terlalu pendek untuk layout tablet. */
  const layout = w >= 1200 ? "desktop" : w < 768 || h < 500 ? "mobile" : "tablet";
  return { layout, land: w > h, height: Math.round(h / UI_ZOOM) };
}
const SERVER: Screen = { layout: "mobile", land: false, height: 844 };
let last = SERVER;
function read(): Screen {
  const s = screenOf(window.innerWidth, window.innerHeight);
  if (s.layout !== last.layout || s.land !== last.land || s.height !== last.height) last = s;
  return last;
}
export const useScreen = () =>
  useSyncExternalStore(
    (l) => {
      let frame = 0;
      const onResize = () => {
        if (!frame) {
          frame = requestAnimationFrame(() => {
            frame = 0;
            l();
          });
        }
      };
      window.addEventListener("resize", onResize, { passive: true });
      return () => {
        cancelAnimationFrame(frame);
        window.removeEventListener("resize", onResize);
      };
    },
    read,
    () => SERVER,
  );
