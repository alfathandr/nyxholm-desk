import { useSyncExternalStore } from "react";

export type Layout = "mobile" | "tablet" | "desktop";
export interface Screen {
  layout: Layout;
  /** Hanya berarti di tablet. */
  land: boolean;
  height: number;
}
export function screenOf(w: number, h: number): Screen {
  /* Ponsel yang diputar terlalu pendek untuk layout tablet. */
  const layout = w >= 1200 ? "desktop" : w < 768 || h < 500 ? "mobile" : "tablet";
  return { layout, land: w > h, height: h };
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
      window.addEventListener("resize", l);
      return () => window.removeEventListener("resize", l);
    },
    read,
    () => SERVER,
  );
