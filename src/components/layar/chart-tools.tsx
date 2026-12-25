"use client";

import { useState } from "react";
import { DrawingTools } from "@/components/ui/chart";
import type { Candle, ChartGeometry, Symbol4 } from "@/components/ui/types";
import type { DrawTool, Space } from "@/lib/desk/drawings";
import type { Signal } from "@/lib/desk/signal";
import type { ShownSetup } from "./setups";
import { DrawLayer, useDrawings } from "./draw-layer";

type Tool = DrawTool | "cursor";
const PLAN = "Tekan harga entry, atau tarik untuk menentukan jaraknya.";
const HINT: Partial<Record<Tool, string>> = {
  "ob-bull": PLAN,
  "ob-bear": PLAN,
  measure: "Tarik dari harga awal ke harga akhir.",
  frvp: "Tarik dari candle awal ke candle akhir.",
};

/** Alat gambar beserta lapisannya. Dipakai chart pemilik, layar pantau, dan chart tamu. */
export function useChartTools(
  sym: Symbol4,
  o: { magnet: boolean; onMagnet: () => void; say: (text: string, long?: boolean) => unknown; space?: Space },
) {
  const { say } = o;
  const [tool, setTool] = useState<Tool>("cursor");
  const drawings = useDrawings(sym, o.space);
  const stop = () => setTool("cursor");
  const tools = (layout: "horizontal" | "vertical") => {
    const try_ = (ok: boolean) => ok || say("Belum ada gambar di chart ini.");
    return (
      <DrawingTools
        profile
        layout={layout}
        tool={tool}
        onTool={(k) => {
          const next = k === tool ? "cursor" : (k as Tool);
          setTool(next);
          if (HINT[next]) say(HINT[next], true);
        }}
        magnet={o.magnet}
        onMagnet={o.onMagnet}
        onUndo={() => try_(drawings.undo())}
        onRedo={() => (drawings.redo() ? true : say("Tidak ada gambar untuk diulangi."))}
        onClear={() => try_(drawings.clear())}
      />
    );
  };
  const layer = (
    g: ChartGeometry,
    d: {
      candles: Candle[];
      step: number;
      digits: number;
      lot: string;
      money: (side: "buy" | "sell", entry: number, exit: number) => string | null;
      signal: Signal | ShownSetup | null;
      note: string | null;
      onHide?: () => void;
    },
  ) => (
    <DrawLayer
      g={g}
      {...d}
      list={drawings.list}
      tool={tool === "cursor" ? null : tool}
      magnet={o.magnet}
      onAdd={(x) => {
        drawings.add(x);
        stop();
      }}
      onChange={drawings.change}
      onRemove={drawings.remove}
      onDone={stop}
    />
  );
  return { stop, tools, layer };
}
