"use client";

import type { ReactNode } from "react";
import { BotRow, BotTile, Button, EventRow, InstrumentMark, PositionCard, TradeRow } from "@/components/ui";
import type { Symbol4 } from "@/components/ui/types";
import { cx } from "@/components/ui/base";
import { calendar } from "@/lib/desk/account";
import { useActiveSymbol, useAutopilot, useBots, useChart, useHistory, useOrders, usePositions } from "@/lib/desk/data";
import { useBotViews, useNow, usePending, usePositionViews, useTrades } from "@/lib/desk/views";
import { Empty, Load } from "./parts";
import { NO_SHARE } from "./shell";
import { useUi } from "./ui-state";

/** Tanpa `two`, kartu disusun satu kolom mengikuti wadahnya. */
const Grid = ({ two, children }: { two?: boolean | undefined; children: ReactNode }) =>
  two ? <div className="ly-two">{children}</div> : children;

export function Positions({ two, bots, first, empty }: { two?: boolean; bots?: boolean; first?: Symbol4; empty: ReactNode }) {
  const { say } = useUi();
  const all = usePositionViews();
  const rows = all
    .filter((p) => !bots || (p.bot !== "manual" && p.bot !== "unknown"))
    .sort((a, b) => Number(b.symbol === first) - Number(a.symbol === first));
  return (
    <Load name="Posisi" of={usePositions()}>
      {rows.length ? (
        <Grid two={two}>
          {rows.map(({ id, raw: _raw, ...p }) => (
            <PositionCard key={id} {...p} {...(bots ? { readOnly: true } : { locked: true, onShare: () => say(NO_SHARE) })} />
          ))}
        </Grid>
      ) : (
        empty
      )}
    </Load>
  );
}

export function BotTiles() {
  const { open } = useUi();
  const views = useBotViews();
  return (
    <Load name="Bot" of={[useBots(), useAutopilot()]}>
      <div className="ly-two">
        {views.map((b) => (
          <BotTile
            key={b.bot}
            bot={b.bot}
            {...(b.mode ? { mode: b.mode } : {})}
            instruments={b.instruments}
            {...(b.aiGuard === undefined ? {} : { aiGuard: b.aiGuard })}
            {...(b.note ? { note: b.note } : {})}
            status={b.status}
            enabled={b.enabled}
            pnl={b.pnl}
            {...(b.tone ? { tone: b.tone } : {})}
            locked
            onOpen={() => open({ kind: "bot", bot: b.bot })}
          />
        ))}
      </div>
    </Load>
  );
}

/** Dengan `at`, hanya bot yang menyala di instrumen itu. */
export function BotRows({ at }: { at?: Symbol4 }) {
  const { open } = useUi();
  const views = useBotViews().filter((b) => !at || (b.enabled && b.instruments.includes(at)));
  return (
    <Load name="Bot" of={[useBots(), useAutopilot()]}>
      {views.map((b) => (
        <BotRow
          key={b.bot}
          bot={b.bot}
          {...(b.mode ? { mode: b.mode } : {})}
          instruments={b.instruments}
          {...(b.aiGuard === undefined ? {} : { aiGuard: b.aiGuard })}
          {...(b.note ? { note: b.note } : {})}
          status={b.status}
          enabled={b.enabled}
          pnl={b.pnl}
          {...(b.tone ? { tone: b.tone } : {})}
          locked
          onOpen={() => open({ kind: "bot", bot: b.bot })}
        />
      ))}
      {views.length ? null : (
        <div className="t-wide">
          <Empty>Belum ada bot yang aktif di instrumen ini.</Empty>
        </div>
      )}
    </Load>
  );
}

export function Trades({ two, max }: { two?: boolean; max?: number }) {
  const { say } = useUi();
  const rows = useTrades().slice(0, max ?? 50);
  return (
    <Load name="Riwayat" of={useHistory()}>
      {rows.length ? (
        <Grid two={two}>
          {rows.map(({ id, ...t }) => (
            <TradeRow key={id} {...t} onShare={() => say(NO_SHARE)} />
          ))}
        </Grid>
      ) : (
        <Empty>Belum ada trade yang ditutup.</Empty>
      )}
    </Load>
  );
}

export function Pending({ wide, empty }: { wide?: boolean; empty?: ReactNode }) {
  const rows = usePending();
  const { screen } = useUi();
  const mobile = screen.layout === "mobile";
  return (
    <Load name="Order" of={useOrders()}>
      {rows.map((o) => (
        <div key={o.id} className="ly-order" style={mobile ? { padding: 12 } : undefined}>
          <InstrumentMark symbol={o.symbol} size={mobile ? 40 : 36} />
          <div className={cx("nx-grow", wide && "nx-row")} style={wide ? { gap: 12 } : { display: "grid", gap: 2 }}>
            <span className="num-md">{o.symbol}</span>
            <span className={cx(wide ? "body" : "caption", "nx-num nx-muted")}>{o.text}</span>
          </div>
          <Button variant="neutral" {...(wide ? { size: "s" as const } : {})} disabled>
            Batalkan
          </Button>
        </div>
      ))}
      {rows.length ? null : empty}
    </Load>
  );
}

/** Kalender ikut dalam jawaban candle instrumen aktif. */
export function Calendar() {
  const active = useActiveSymbol();
  const now = useNow(30_000);
  const chart = useChart(active ?? "XAUUSD", "M5");
  const source = chart.full?.economicCalendar;
  const rows = calendar(source?.events ?? [], now);
  return (
    <Load name="Kalender" of={chart.query}>
      {rows.map(({ id, ...e }) => (
        <EventRow key={id} {...e} />
      ))}
      {rows.length ? null : (
        <Empty>
          {!source || source.status === "unavailable" ? "Sumber kalender sedang tidak tersedia." : "Tidak ada rilis terdekat."}
        </Empty>
      )}
    </Load>
  );
}
