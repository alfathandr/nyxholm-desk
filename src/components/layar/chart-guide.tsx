"use client";

import { BOTS, IconButton } from "@/components/ui/base";
import { botVar, glyph } from "@/components/ui/chart-math";
import type { BotId, ChartGeometry } from "@/components/ui/types";

const SHAPES = [
  ["S", "Sweep"],
  ["E", "Engulfing"],
  ["T", "Tweezer"],
  ["H", "Hammer atau Star"],
] as const;
const STATES = [
  ["var(--surface-3)", 1, "Menunggu konfirmasi"],
  ["var(--chart-candle-up)", 1, "Terkonfirmasi Buy"],
  ["var(--chart-candle-down)", 1, "Terkonfirmasi Sell"],
  ["var(--surface-3)", 0.4, "Gagal"],
] as const;
const MAKERS: BotId[] = ["ai_autopilot", "mm_hunter", "hyper_scalper", "trend_runner", "manual"];

/** Arti simbol di chart, di kanan atas area candle. Bila ditutup, tersisa satu tombol kecil. */
export function ChartGuide({
  g,
  open,
  patterns,
  onOpen,
}: {
  g: ChartGeometry;
  open: boolean;
  patterns: boolean;
  onOpen: (open: boolean) => void;
}) {
  const place = { top: g.top + 4, left: g.plot - 8 };
  if (!open)
    return (
      <div className="nx-guide-btn" style={place}>
        <IconButton variant="ghost" icon="info" label="Tampilkan legenda" onClick={() => onOpen(true)} />
      </div>
    );
  return (
    <section
      className="nx-guide"
      aria-label="Legenda chart"
      style={{ ...place, maxWidth: g.plot - 16, maxHeight: g.height - g.top - 8 }}
    >
      <header>
        <IconButton variant="ghost" icon="close" label="Sembunyikan legenda" onClick={() => onOpen(false)} />
      </header>
      {patterns ? (
        <>
          <ul>
            {SHAPES.map(([k, name]) => (
              <li key={k}>
                <i>{k}</i>
                {name}
              </li>
            ))}
          </ul>
          <ul>
            {STATES.map(([fill, opacity, name]) => (
              <li key={name}>
                <i style={{ background: fill, opacity }} />
                {name}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      <ul>
        {MAKERS.map((b) => (
          <li key={b}>
            <svg width="16" height="16" viewBox="-8 -8 16 16" aria-hidden>
              <path d={glyph(b, 6)} fill={botVar(b)} />
            </svg>
            {BOTS[b].name}
          </li>
        ))}
        <li>
          <svg width="16" height="16" viewBox="-8 -8 16 16" aria-hidden>
            <circle r="5" fill="none" stroke="var(--text-muted)" strokeWidth="2" />
          </svg>
          Order ditutup
        </li>
      </ul>
    </section>
  );
}
