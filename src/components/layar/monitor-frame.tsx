"use client";

import { useRef, useState, type PointerEvent, type ReactNode } from "react";
import { cx, Delta, Icon, IconButton, Segmented } from "@/components/ui/base";
import type { Symbol4, Tone } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { SYMBOLS } from "@/lib/desk/base";
import type { Space } from "@/lib/desk/drawings";
import { TIMEFRAMES } from "@/lib/desk/market";
import { LAYOUTS, loadMonitor, saveMonitor, swap, type MonitorState } from "@/lib/desk/monitor";
import { useRoom } from "./room";

const SYMBOL_OPTIONS = SYMBOLS.map((s) => ({ value: s, label: s.slice(0, 3) }));
export type UsePane = (
  sym: Symbol4,
  tf: TradingTimeframe,
) => { price: string; change: string; tone: Tone; view: (height: number) => ReactNode };

function Pane({
  usePane,
  sym,
  tf,
  target,
  onSym,
  onTf,
  onOpen,
  onDrag,
}: {
  usePane: UsePane;
  sym: Symbol4;
  tf: TradingTimeframe;
  /** Kotak lain sedang ditarik di atas kotak ini. */
  target: boolean;
  onSym: (s: Symbol4) => void;
  onTf: (tf: TradingTimeframe) => void;
  onOpen: () => void;
  onDrag: { [K in "onPointerDown" | "onPointerMove" | "onPointerUp" | "onPointerCancel"]: (e: PointerEvent) => void };
}) {
  const t = usePane(sym, tf);
  const [ref, height] = useRoom(true, 320);
  return (
    <section data-pane={sym} aria-label={`Chart ${sym}`} className={cx("ly-pane", target && "is-target")}>
      <header>
        <span className="ly-pane-grip" title="Tarik untuk memindahkan" {...onDrag}>
          <Icon name="move" size={20} />
        </span>
        <Segmented variant="quiet" size="s" label="Instrumen kotak ini" options={SYMBOL_OPTIONS} value={sym} onChange={onSym} />
        <span className="ly-pane-price nx-grow">
          <span className="num-md nx-num">{t.price}</span>
          <Delta value={t.change} tone={t.tone} size="sm" icon={false} />
        </span>
        <Segmented
          variant="quiet"
          size="s"
          label="Timeframe kotak ini"
          options={TIMEFRAMES.map((v) => ({ value: v, label: v }))}
          value={tf}
          onChange={onTf}
        />
        <IconButton variant="ghost" icon="fullscreen" label={`Buka ${sym}`} onClick={onOpen} />
      </header>
      <div ref={ref} className="ly-fill ly-chart">
        {t.view(height)}
      </div>
    </section>
  );
}

/** Layar pantau desktop: beberapa instrumen sekaligus, untuk pemilik dan tamu. Instrumen aktif di server tidak berubah. */
export function MonitorFrame({
  usePane,
  space = "",
  end,
  onOpen,
  onClose,
}: {
  /** Hook isi satu kotak. Fungsinya harus tetap sama selama layar terbuka. */
  usePane: UsePane;
  space?: Space;
  end?: ReactNode;
  onOpen: (s: Symbol4) => void;
  onClose: () => void;
}) {
  const [s, set] = useState(() => loadMonitor(space));
  const up = (next: MonitorState) => {
    set(next);
    saveMonitor(next, space);
  };
  const [drag, setDrag] = useState<{ from: number; over: number } | null>(null);
  const area = useRef<HTMLDivElement>(null);
  const shown = s.panes.slice(0, LAYOUTS.find((l) => l.id === s.layout)!.count);
  const under = (e: PointerEvent) =>
    [...area.current!.children].findIndex((c) => {
      const b = c.getBoundingClientRect();
      return e.clientX >= b.left && e.clientX <= b.right && e.clientY >= b.top && e.clientY <= b.bottom;
    });
  const screen = () =>
    void (document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen()).catch(() => {});
  return (
    <main className="ly-fill ly-col">
      <h1 className="nx-sr">Pantau beberapa instrumen</h1>
      <div className="ly-monitor-bar">
        <div role="group" aria-label="Susunan chart" className="nx-row">
          {LAYOUTS.map((l) => (
            <IconButton
              key={l.id}
              variant="ghost"
              icon={l.id}
              label={l.label}
              active={l.id === s.layout}
              onClick={() => up({ ...s, layout: l.id })}
            />
          ))}
        </div>
        <span className="nx-grow" />
        {end}
        <IconButton variant="ghost" icon="fullscreen" label="Layar penuh browser" onClick={screen} />
        <IconButton variant="ghost" icon="close" label="Tutup layar pantau" onClick={onClose} />
      </div>
      <div ref={area} className={`ly-fill ly-monitor is-${s.layout}`}>
        {shown.map((p, i) => (
          <Pane
            key={p.sym}
            usePane={usePane}
            sym={p.sym}
            tf={p.tf}
            target={drag?.over === i && drag.from !== i}
            onSym={(sym) =>
              up({
                ...s,
                panes: swap(
                  s.panes,
                  i,
                  s.panes.findIndex((x) => x.sym === sym),
                ),
              })
            }
            onTf={(tf) => up({ ...s, panes: s.panes.map((x, k) => (k === i ? { ...x, tf } : x)) })}
            onOpen={() => {
              onOpen(p.sym);
              onClose();
            }}
            onDrag={{
              onPointerDown: (e) => {
                if (!e.isPrimary || e.button) return;
                e.currentTarget.setPointerCapture(e.pointerId);
                setDrag({ from: i, over: i });
              },
              onPointerMove: (e) => drag && setDrag({ ...drag, over: under(e) }),
              onPointerUp: () => {
                if (drag && drag.over >= 0 && drag.over !== drag.from) up({ ...s, panes: swap(s.panes, drag.from, drag.over) });
                setDrag(null);
              },
              onPointerCancel: () => setDrag(null),
            }}
          />
        ))}
      </div>
    </main>
  );
}
