import type {
  CustomData,
  CustomSeriesOptions,
  CustomSeriesPricePlotValues,
  CustomSeriesWhitespaceData,
  ICustomSeriesPaneRenderer,
  ICustomSeriesPaneView,
  PaneRendererCustomData,
  PriceToCoordinateConverter,
  UTCTimestamp,
} from "lightweight-charts";
import { customSeriesDefaultOptions } from "lightweight-charts";

export type SeriesStyle = "candles" | "hollow" | "bars" | "line" | "area";
export interface CandlePoint extends CustomData<UTCTimestamp> {
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
}
export interface CandleOptions extends CustomSeriesOptions {
  mode: SeriesStyle;
  volume: boolean;
  up: string;
  down: string;
  hollow: string;
  accent: string;
}

type DrawTarget = Parameters<ICustomSeriesPaneRenderer["draw"]>[0];

/** Candle, volume, dan garis dengan ukuran persis desain: badan 64% jarak candle, sumbu 1,2 px, volume 12% tinggi. */
class Renderer implements ICustomSeriesPaneRenderer {
  data: PaneRendererCustomData<UTCTimestamp, CandlePoint> | null = null;
  opt: CandleOptions | null = null;

  draw(target: DrawTarget, toY: PriceToCoordinateConverter): void {
    const { data, opt } = this;
    if (!data?.visibleRange || !opt) return;
    const seen = data.bars.slice(Math.max(0, data.visibleRange.from), data.visibleRange.to);
    if (!seen.length) return;
    target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
      const H = mediaSize.height - 1; /* lihat ukuran kanvas di price-chart.tsx */
      const bw = Math.max(1.5, data.barSpacing * 0.64);
      const Y = (p: number) => toY(p) ?? 0;
      if (opt.volume) {
        const max = Math.max(...seen.map((b) => b.originalData.v)) || 1;
        ctx.globalAlpha = 0.28;
        for (const { x, originalData: c } of seen) {
          const h = (c.v / max) * H * 0.12;
          ctx.fillStyle = c.c >= c.o ? opt.up : opt.down;
          ctx.fillRect(x - bw / 2, H - h, bw, h);
        }
        ctx.globalAlpha = 1;
      }
      if (opt.mode === "line" || opt.mode === "area") {
        const path = new Path2D();
        seen.forEach((b, i) => (i ? path.lineTo(b.x, Y(b.originalData.c)) : path.moveTo(b.x, Y(b.originalData.c))));
        if (opt.mode === "area") {
          const fill = new Path2D(path);
          fill.lineTo(seen[seen.length - 1]!.x, H);
          fill.lineTo(seen[0]!.x, H);
          ctx.globalAlpha = 0.1;
          ctx.fillStyle = opt.accent;
          ctx.fill(fill);
          ctx.globalAlpha = 1;
        }
        ctx.strokeStyle = opt.accent;
        ctx.lineWidth = 2;
        ctx.lineJoin = "round";
        ctx.stroke(path);
        return;
      }
      for (const { x, originalData: c } of seen) {
        const up = c.c >= c.o;
        const color = up ? opt.up : opt.down;
        ctx.strokeStyle = color;
        ctx.beginPath();
        if (opt.mode === "bars") {
          ctx.lineWidth = 1.5;
          ctx.moveTo(x, Y(c.h));
          ctx.lineTo(x, Y(c.l));
          ctx.moveTo(x - bw / 2, Y(c.o));
          ctx.lineTo(x, Y(c.o));
          ctx.moveTo(x, Y(c.c));
          ctx.lineTo(x + bw / 2, Y(c.c));
          ctx.stroke();
          continue;
        }
        ctx.lineWidth = 1.2;
        ctx.moveTo(x, Y(c.h));
        ctx.lineTo(x, Y(c.l));
        ctx.stroke();
        ctx.beginPath();
        ctx.roundRect(x - bw / 2, Y(Math.max(c.o, c.c)), bw, Math.max(1.2, Math.abs(Y(c.o) - Y(c.c))), bw > 5 ? 1 : 0);
        ctx.fillStyle = opt.mode === "hollow" && up ? opt.hollow : color;
        ctx.lineWidth = 1;
        ctx.fill();
        ctx.stroke();
      }
    });
  }
}

export class CandleSeriesView implements ICustomSeriesPaneView<UTCTimestamp, CandlePoint, CandleOptions> {
  private readonly pane = new Renderer();

  renderer(): ICustomSeriesPaneRenderer {
    return this.pane;
  }
  update(data: PaneRendererCustomData<UTCTimestamp, CandlePoint>, options: CandleOptions): void {
    this.pane.data = data;
    this.pane.opt = options;
  }
  priceValueBuilder(row: CandlePoint): CustomSeriesPricePlotValues {
    return [row.h, row.l, row.c];
  }
  isWhitespace(data: CandlePoint | CustomSeriesWhitespaceData<UTCTimestamp>): data is CustomSeriesWhitespaceData<UTCTimestamp> {
    return (data as Partial<CandlePoint>).c === undefined;
  }
  defaultOptions(): CandleOptions {
    return {
      ...customSeriesDefaultOptions,
      mode: "candles",
      volume: true,
      up: "#2ccf80",
      down: "#ff5f6c",
      hollow: "#0f1211",
      accent: "#2bf080",
      priceLineVisible: false,
      lastValueVisible: false,
    };
  }
}
