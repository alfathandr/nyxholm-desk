"use client";

import { useEffect } from "react";
import { Icon } from "@/components/ui/base";
import type { Candle, ChartGeometry, Symbol4 } from "@/components/ui/types";
import { alertStore, useAlerts } from "@/lib/desk/alerts";
import { indexOfTime, type Space } from "@/lib/desk/drawings";
import { HINT_NAME, type Signal } from "@/lib/desk/signal";

const SIZE = 44;

/**
 * Kotak Rekomendasi Entry muncul sendiri di setiap sinyal baru dan bisa ditutup. Yang ditutup meninggalkan satu simbol di
 * candle sinyalnya untuk membukanya lagi.
 */
export function useHintBox({
  sym,
  space = "",
  main,
  on,
  signal,
  candles,
  step,
}: {
  sym: Symbol4;
  space?: Space;
  /** Chart utama. Kotak layar pantau tidak mengubah pilihan di sini. */
  main: boolean;
  /** Tombol Rekomendasi Entry menyala. */
  on: boolean;
  signal: Signal | null | undefined;
  candles: Candle[];
  /** Lebar satu candle dalam detik. */
  step: number;
}) {
  const { closed } = useAlerts(space);
  const live = on && signal?.state === "open" ? signal : null;
  const hidden = !!live && closed[sym] === live.at;
  const mark = (at: number | null) => {
    const { set, read } = alertStore(space);
    const { [sym]: _, ...rest } = read().closed;
    set({ closed: at === null ? rest : { ...rest, [sym]: at } });
  };
  /* Menyalakan lagi tombolnya selalu menampilkan kotaknya. */
  const forget = main && !on && closed[sym] !== undefined;
  useEffect(() => {
    if (!forget) return;
    const { set, read } = alertStore(space);
    const { [sym]: _, ...rest } = read().closed;
    set({ closed: rest });
  }, [forget, space, sym]);

  const layer = (g: ChartGeometry) => {
    if (!live || !hidden || g.focused) return null;
    const i = indexOfTime(candles, live.at, step);
    const c = candles[Math.max(0, Math.min(candles.length - 1, Math.round(i)))]!;
    const buy = live.side === "buy";
    const x = Math.max(14, g.x(i));
    /* Di sisi yang berlawanan dengan penanda order, dan menjauh bila ada tanda pola di sana. */
    let y = buy ? g.y(c.h) - 18 : g.y(c.l) + 18;
    for (const p of g.patterns ?? []) if (Math.abs(p.x - x) < 22 && Math.abs(p.y - y) < 24) y = p.y + (buy ? -24 : 24);
    y = Math.min(g.height - 14, Math.max(g.top + 14, y));
    return (
      <button
        type="button"
        className="nx-hintmark"
        data-side={live.side}
        aria-label={`Buka ${HINT_NAME} ${buy ? "Buy" : "Sell"}`}
        style={{ left: x - SIZE / 2, top: y - SIZE / 2, width: SIZE, height: SIZE }}
        onClick={(e) => {
          e.stopPropagation();
          mark(null);
        }}
      >
        <span>
          <Icon name="hint" size={14} />
        </span>
      </button>
    );
  };
  const shown = hidden ? null : live;
  /* SL dan TP ikut dimuat di skala harga, kecuali kotaknya jauh lebih tinggi daripada gerak candle. */
  const recent = candles.slice(-100);
  const [lo, hi] = [Math.min(...recent.map((c) => c.l)), Math.max(...recent.map((c) => c.h))];
  const ends = shown ? [shown.sl, shown.tp ?? shown.entry] : [];
  const tall = Math.max(hi, ...ends) - Math.min(lo, ...ends);
  /* Ruang di atasnya untuk nama dan tombol tutup. */
  const fit = shown && tall <= (hi - lo) * 2 ? [...ends, Math.max(...ends) + tall * 0.1] : [];
  return { shown, fit, close: () => live && mark(live.at), layer };
}
