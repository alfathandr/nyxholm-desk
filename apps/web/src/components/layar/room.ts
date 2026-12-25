import { useLayoutEffect, useRef, useState } from "react";

/** Bilah filter bot dan zoom di bawah chart, ditambah jarak dalam kartunya. */
const CHART_REST = 56;
/** Tinggi yang benar-benar tersisa untuk chart. Bilah alat bisa dua baris dan pita peringatan bisa muncul. */
export function useRoom(on: boolean, fallback: number) {
  const ref = useRef<HTMLDivElement>(null);
  const [room, setRoom] = useState<number | null>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!on || !el) return setRoom(null);
    const read = () => setRoom(Math.max(200, el.clientHeight - CHART_REST));
    read();
    const ro = new ResizeObserver(read);
    ro.observe(el);
    return () => ro.disconnect();
  }, [on]);
  return [ref, on ? (room ?? fallback) : fallback] as const;
}
